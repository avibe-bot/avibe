"""Hosted-only, read-only proof that Desktop first-open adopts a script-installed service."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import platform
import plistlib
import pwd
import re
import signal
import sqlite3
import ssl
import stat
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
    from scripts import smoke_published_intel_desktop as intel_smoke
except ImportError:  # pragma: no cover - direct invocation from scripts/
    import smoke_published_intel_desktop as intel_smoke  # type: ignore[no-redef]

REPO = intel_smoke.REPO
ARM = intel_smoke.ARM
PORT = intel_smoke.PORT
MAX_WHEEL_BYTES = 256 * 1024 * 1024
MAX_CONTROL_HTML_BYTES = 262_144
REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "install.sh"
BOOTSTRAP_LOG_REL = Path("Library/Application Support/bot.avibe.desktop/bootstrap.log")
LAUNCH_AGENTS_REL = Path("Library/LaunchAgents")
DESKTOP_BUNDLE_ID = "bot.avibe.desktop"
TRANSIENT_DESKTOP_LABEL_RE = re.compile(r"^application\.bot\.avibe\.desktop\.[0-9]+(?:\.[0-9]+)*$")
RESULT_FILENAME = "desktop-first-open-attach.json"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
BOOTSTRAP_RECORD_RE = re.compile(
    r'^(?P<ts>\S+) (?P<event>[A-Za-z0-9_.-]+) app="(?P<app>(?:\\.|[^"\\])*)"'
    r'(?P<fields>(?: [A-Za-z0-9_.-]+="(?:\\.|[^"\\])*")*)$'
)
BOOTSTRAP_FIELD_RE = re.compile(r' ([A-Za-z0-9_.-]+)="((?:\\.|[^"\\])*)"')

# Exact relative paths inside ~/.avibe whose regular-file bytes may legitimately
# change while the running script service serves read-only probes and WebView
# loads, even when a plain HTTP control run cannot deterministically align every
# timer or WAL write with the Desktop window. File kind (regular vs symlink/dir),
# permissions (mode), and presence are STILL strictly verified for every entry.
#
# Note on logical state coverage:
# - `state/update_state.json`: only `last_activity_at` and `last_check_at` may
#   change; all other fields (including `blocked_auto_update_*` and
#   `package_failure`) are strictly compared via `protected_update_state()`.
# - `state/vibe.sqlite-wal` / `-shm`: raw WAL/SHM bytes are excluded from byte
#   equality (internal telemetry tables may write frames), while the 15 core
#   tables in `PROTECTED_SQLITE_TABLES` are logically verified across main DB +
#   WAL via `sqlite_core_state()`.
AVIBE_CONTENT_MUTATION_ALLOWLIST: dict[str, str] = {
    "logs/vibe_remote.log": "controller appends routine runtime/IPC log lines while serving",
    "logs/vibe_ui.log": "UI server appends HTTP/SSE access lines when Desktop connects",
    "runtime/service_stdout.log": "controller captured stdout appends runtime output",
    "runtime/service_stderr.log": "controller captured stderr appends runtime output",
    "runtime/ui_stdout.log": "UI server captured stdout appends uvicorn access logs",
    "runtime/ui_stderr.log": "UI server captured stderr appends uvicorn access logs",
    "runtime/service.lock": "flock file opened by /ready service-ownership probes",
    "runtime/ui-start.lock": "flock file opened by UI runtime probes",
    "config/.config.json.lock": "flock file opened by read-only config/local-instance helpers",
    "config/config.json.lock": "flock file opened by read-only config/local-instance helpers",
    "runtime/model-hub/engine/lifecycle-status.json": "Model Hub engine monitor refreshes lifecycle status on its timer",
    "runtime/remote-access-tunnel-quality.json": "UI/controller remote-access monitor updates tunnel quality state (vibe/remote_access.py:379)",
    "runtime/remote-access-tunnel-quality-history.json": "UI/controller remote-access monitor updates tunnel quality history (vibe/remote_access.py:383)",
    "state/latest_versions.json": "UpdateChecker writes non-authoritative published-version cache (core/latest_version_cache.py:85)",
    "state/update_state.json": "UpdateChecker updates last_activity_at/last_check_at; all other fields verified logically",
    "state/update_state.json.lock": "flock file opened by read-only UpdateState.load()",
    "state/vibe.sqlite-wal": "SQLite WAL frames; core tables verified logically via PROTECTED_SQLITE_TABLES",
    "state/vibe.sqlite-shm": "SQLite WAL shared-memory index updates read-mark slots on read-only SELECTs",
}

# Exact path patterns for service-owned ambient creations that may happen lazily
# when the WebView loads JS routes not exercised by the plain HTTP control fetch.
# Directories and files are separated strictly; symlinks are NEVER allowlisted.
AVIBE_AMBIENT_CREATION_PATTERNS: tuple[tuple[re.Pattern[str], frozenset[str], str], ...] = (
    (
        re.compile(r"^runtime/ui-assets(?:/(?:files|builds))?$"),
        frozenset({"dir"}),
        "UI asset archive root/files/builds directories (vibe/ui_asset_archive.py:114-117)",
    ),
    (
        re.compile(r"^runtime/ui-assets/files/[A-Za-z0-9_][A-Za-z0-9._-]*$"),
        frozenset({"file"}),
        "flat hashed Web UI asset archived on first HTTP load (vibe/ui_asset_archive.py:45,107-136)",
    ),
    (
        re.compile(r"^runtime/ui-assets/builds/[0-9a-f]{16}\.json$"),
        frozenset({"file"}),
        "Web UI asset build manifest written on first HTTP load (vibe/ui_asset_archive.py:138-144)",
    ),
    (
        re.compile(r"^runtime/install-generations/[^/]+/(?:.+/)?__pycache__$"),
        frozenset({"dir"}),
        "Python __pycache__ directory inside active install generation on lazy route import",
    ),
    (
        re.compile(r"^runtime/install-generations/[^/]+/(?:.+/)?__pycache__/[^/]+\.pyc(?:\.[0-9]+)?$"),
        frozenset({"file"}),
        "Python compiled bytecode .pyc inside active install generation on lazy route import",
    ),
    (
        re.compile(r"^runtime/remote-access-tunnel-quality(?:-history)?\.json$"),
        frozenset({"file"}),
        "UI/controller remote-access monitor writes exact tunnel quality files (vibe/remote_access.py:379,383)",
    ),
    (
        re.compile(r"^bots(?:/main)?$"),
        frozenset({"dir"}),
        "controller lazily creates the built-in bots/main workspace directory on first access",
    ),
    (
        re.compile(r"^config/\.?config\.json\.lock$"),
        frozenset({"file"}),
        "flock file created on demand by read-only config/local-instance helpers",
    ),
    (
        re.compile(r"^state/latest_versions\.json$"),
        frozenset({"file"}),
        "non-authoritative published-version cache written by 30s UpdateChecker timer (core/latest_version_cache.py:85)",
    ),
)

# Core user/instance SQLite tables verified logically across main DB + WAL.
PROTECTED_SQLITE_TABLES: tuple[str, ...] = (
    "alembic_version",
    "state_meta",
    "agents",
    "configured_assistants",
    "scopes",
    "scope_settings",
    "agent_sessions",
    "messages",
    "run_definitions",
    "show_pages",
    "vault_secrets",
    "vault_grants",
    "vault_policy",
    "remote_access_authorizations",
    "remote_account_pairings",
    "browser_account_links",
)

# Only periodic background retention markers are excluded from `state_meta`;
# all persistent routing/config keys (e.g. `default_agent_name`) stay protected.
STATE_META_AMBIENT_KEYS: frozenset[str] = frozenset(
    {
        "agent_events_trace_retention.last_run",
        "agent_events_trace_retention.lease",
    }
)

UPDATE_STATE_VOLATILE_KEYS: frozenset[str] = frozenset({"last_activity_at", "last_check_at"})

# Exact loopback URLs exercised during the plain-HTTP (no JS / no WebView)
# control phase: `/` is `LoopbackOrigin::navigation_url()`, the first page
# Desktop opens at `runtime.start.navigation`, plus initial read-only endpoints.
CONTROL_HTTP_PATHS: tuple[str, ...] = (
    "/",
    "/ready",
    "/health",
    "/api/version",
    "/api/config",
    "/api/desktop/capabilities",
    "/api/desktop/local-instance",
    "/api/desktop/computer-use/status",
    "/api/bots",
    "/api/remote-access/status",
)

# Exact file name of GitHub Actions' macOS Hosted Compute Agent LaunchAgent in the
# real runner user's `~/Library/LaunchAgents` directory. The GitHub Actions runner
# image agent may rewrite this plist during a job; never allow any other plist or
# any change in the isolated `$HOME/Library/LaunchAgents` directory or launchctl.
RUNNER_AMBIENT_REAL_LAUNCH_AGENTS = frozenset({"hca.plist"})

STAGES = (
    "admission",
    "gui_session",
    "wheel_verify",
    "signed_checksums",
    "dmg_checksum",
    "dmg_signature",
    "dmg_notarization",
    "script_install",
    "script_start",
    "before_snapshot",
    "control_phase",
    "app_install",
    "app_signature",
    "app_notarization",
    "quarantine",
    "app_launch",
    "bootstrap_attach",
    "attach_assertions",
    "app_quit",
    "service_alive_after_quit",
    "script_stop",
    "upgrade_wheel_verify",
    "peer_dmg_verify",
    "case_a",
    "case_b",
    "case_c1",
    "case_c2",
    "case_e",
    "case_d_restart",
    "case_d_upgrade",
    "case_d_long_gap",
    "case_d_retry_with_service_down",
    "m1_offer_only",
    "m2a_journal_rollback",
    "m2b_journal_completed",
    "m3_stopped_home",
    "m5_trampoline_stop_refusal",
)


class AttachAssertionError(ValueError):
    """Structured failure raised by attach/post-quit checks."""

    def __init__(self, reason: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details or {}


@dataclass(frozen=True)
class FileEntry:
    """Observed metadata and digest for one filesystem entry (no symlink traversal)."""

    kind: str  # "dir", "file", "symlink", "socket", "other"
    mode: int
    sha256: str | None = None
    link_target: str | None = None


@dataclass(frozen=True)
class AttachSnapshot:
    service_pid: int
    ui_pid: int
    avibe_tree: dict[str, FileEntry]
    config_sha256: str
    launch_agents: dict[str, FileEntry]
    real_launch_agents: dict[str, FileEntry]
    launchctl_labels: tuple[str, ...] = ()
    sqlite_core_digests: dict[str, str] | None = None
    update_state_protected: dict[str, Any] | None = None

    @property
    def avibe_files(self) -> tuple[str, ...]:
        return tuple(sorted(self.avibe_tree))


class Evidence:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {
            "tag": None,
            "mode": None,
            "upgrade_tag": None,
            "desktop_version": None,
            "package_version": None,
            "launch_mode": "direct_exec_after_assessment",
            "isolation_scope": "ephemeral_hosted_vm_home_avibe_home_and_real_launch_agents_verified",
            "failure_reason": None,
            "bootstrap_events": [],
            "before_counts": None,
            "control_counts": None,
            "after_counts": None,
            "diff_summary": None,
            "verdicts": dict.fromkeys(STAGES, "not_run"),
            "ms": {},
        }

    @contextmanager
    def stage(self, name: str):
        started = time.monotonic()
        self.data["verdicts"][name] = "fail"
        try:
            yield
        except intel_smoke.MissingAsset:
            self.data["verdicts"][name] = "missing_asset"
            self.data["failure_reason"] = self.data["failure_reason"] or f"{name}_missing_asset"
            raise
        except AttachAssertionError as exc:
            self.data["failure_reason"] = self.data["failure_reason"] or exc.reason
            if exc.details:
                self.data["diff_summary"] = exc.details
            raise
        except intel_smoke.DownloadError:
            self.data["failure_reason"] = self.data["failure_reason"] or f"{name}_download_error"
            raise
        except subprocess.TimeoutExpired:
            self.data["failure_reason"] = self.data["failure_reason"] or f"{name}_timeout"
            raise
        except subprocess.CalledProcessError as exc:
            self.data["failure_reason"] = self.data["failure_reason"] or f"{name}_cmd_exit_{exc.returncode}"
            raise
        except TimeoutError:
            self.data["failure_reason"] = self.data["failure_reason"] or f"{name}_timeout"
            raise
        except Exception as exc:
            self.data["failure_reason"] = self.data["failure_reason"] or f"{name}_{type(exc).__name__}"
            raise
        else:
            self.data["verdicts"][name] = "pass"
        finally:
            self.data["ms"][name] = round((time.monotonic() - started) * 1000)


class _HttpsOnlyApiRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or not parsed.netloc:
            raise AttachAssertionError("github_api_non_https_redirect")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            for hdr_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(hdr_map):
                    if key.lower() == "authorization":
                        del hdr_map[key]
        return redirected


API_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def _https_context() -> ssl.SSLContext:
    verify = ssl.get_default_verify_paths()
    if verify.cafile and Path(verify.cafile).is_file():
        return ssl.create_default_context()
    if Path("/etc/ssl/cert.pem").is_file():
        return ssl.create_default_context(cafile="/etc/ssl/cert.pem")
    return ssl.create_default_context()


def github_api_json(api_path: str, _root: Path, *, token: str | None = None) -> dict[str, Any]:
    """Read GitHub REST API JSON for this repo, authenticating with GITHUB_TOKEN when set.

    Never sends Authorization off `api.github.com` (unredirected header + stripped
    on redirects) and reports closed-field HTTP/network reason codes on failure.
    """
    if not API_PATH_RE.fullmatch(api_path) or api_path.startswith("/") or ".." in Path(api_path).parts:
        raise AttachAssertionError("github_api_invalid_path")
    url = f"{intel_smoke.GH_API}/{api_path}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "avibe-desktop-first-open-attach/1",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    resolved_token = (os.environ.get("GITHUB_TOKEN") or "").strip() if token is None else token.strip()
    if resolved_token:
        request.add_unredirected_header("Authorization", f"Bearer {resolved_token}")
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_https_context()),
        _HttpsOnlyApiRedirectHandler(),
    )
    try:
        with opener.open(request, timeout=30) as response:
            body = response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        remaining = exc.headers.get("X-RateLimit-Remaining", "") if exc.headers else ""
        retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
        exc.close()
        if exc.code == 404:
            raise intel_smoke.MissingAsset(api_path) from exc
        if exc.code in {403, 429} and (remaining == "0" or retry_after or exc.code == 429):
            raise AttachAssertionError("github_api_rate_limited") from exc
        raise AttachAssertionError(f"github_api_http_{exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AttachAssertionError("github_api_network_error") from exc
    if len(body) > 1024 * 1024:
        raise AttachAssertionError("github_api_response_too_large")
    try:
        parsed = json.loads(body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise AttachAssertionError("github_api_invalid_json") from exc
    if not isinstance(parsed, dict):
        raise AttachAssertionError("github_api_non_object")
    return parsed


def github_tag_commit(tag: str, root: Path, *, token: str | None = None) -> str:
    kwargs = {"token": token} if token is not None else {}
    obj = github_api_json(f"git/ref/tags/{tag}", root, **kwargs)["object"]
    if obj["type"] == "tag":
        intel_smoke.require(re.fullmatch(r"[0-9a-f]{40}", obj["sha"]) is not None)
        obj = github_api_json(f"git/tags/{obj['sha']}", root, **kwargs)["object"]
    intel_smoke.require(obj["type"] == "commit" and re.fullmatch(r"[0-9a-f]{40}", obj["sha"]) is not None)
    return obj["sha"]


def signed_digest_for_tag(tag: str, target: str, root: Path, *, token: str | None = None) -> str:
    """Verify signed DMG checksums using authenticated GitHub API tag lookup + intel_smoke verifier."""
    version = intel_smoke._producer["desktop_version_from_tag"](tag)
    dmg_name, *_, sums_name = intel_smoke._producer["asset_names"](version, target)

    def read(name: str, limit: int) -> bytes:
        dest = root / name
        intel_smoke.download(f"{intel_smoke.GH_DOWNLOAD}/{tag}/{name}", dest, limit)
        return dest.read_bytes()

    return intel_smoke._verified_digests(
        tag,
        github_tag_commit(tag, root, token=token),
        version,
        target,
        intel_smoke._updater["checksum_entries"](version, target),
        sums_name,
        read,
        intel_smoke.KEY.read_text(encoding="ascii"),
    )[dmg_name]


def validate_release_tag(tag: str, event: str) -> tuple[str, str]:
    """Accept canonical stable (vX.Y.Z) or RC (gh-vX.Y.ZrcN) tags on dispatch only."""
    intel_smoke.require(event == "workflow_dispatch")
    rc_tag = intel_smoke._producer["RC_TAG"]
    stable_tag = intel_smoke._producer["STABLE_TAG"]
    intel_smoke.require(
        isinstance(tag, str) and (rc_tag.fullmatch(tag) is not None or stable_tag.fullmatch(tag) is not None)
    )
    desktop_version = intel_smoke._producer["desktop_version_from_tag"](tag)
    package_version = intel_smoke._producer["package_version_from_release_tag"](tag)
    return desktop_version, package_version


def published_wheel_asset(
    tag: str,
    package_version: str,
    root: Path,
    *,
    token: str | None = None,
) -> tuple[str, str, int | None]:
    """Read the wheel asset's published SHA-256 digest from the GitHub Release API."""
    kwargs = {"token": token} if token is not None else {}
    release = github_api_json(f"releases/tags/{tag}", root, **kwargs)
    intel_smoke.require(isinstance(release, dict) and release.get("tag_name") == tag and release.get("draft") is False)
    assets = release.get("assets")
    intel_smoke.require(isinstance(assets, list))
    wheel_name = f"avibe_os-{package_version}-py3-none-any.whl"
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == wheel_name]
    if not matches:
        raise intel_smoke.MissingAsset(wheel_name)
    intel_smoke.require(len(matches) == 1)
    raw_digest = matches[0].get("digest")
    intel_smoke.require(isinstance(raw_digest, str) and raw_digest.startswith("sha256:"))
    digest = raw_digest.removeprefix("sha256:")
    intel_smoke.require(HEX64_RE.fullmatch(digest) is not None)
    size = matches[0].get("size")
    if size is not None:
        intel_smoke.require(type(size) is int and 0 < size <= MAX_WHEEL_BYTES)
    return wheel_name, digest, size


def verified_wheel(tag: str, package_version: str, root: Path, *, token: str | None = None) -> Path:
    wheel_name, expected_digest, expected_size = published_wheel_asset(tag, package_version, root, token=token)
    path = root / wheel_name
    intel_smoke.download(f"{intel_smoke.GH_DOWNLOAD}/{tag}/{wheel_name}", path, MAX_WHEEL_BYTES)
    if expected_size is not None:
        intel_smoke.require(path.stat().st_size == expected_size)
    with path.open("rb") as stream:
        intel_smoke.require(hashlib.file_digest(stream, "sha256").hexdigest() == expected_digest)
    return path


def read_pid_file(path: Path) -> int:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or non-regular PID file")
    raw = path.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise ValueError("Malformed PID file")
    return int(raw)


def pid_alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or non-regular file for SHA-256")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _inspect_entry(path: Path) -> FileEntry:
    st = os.lstat(path)
    mode = stat.S_IMODE(st.st_mode)
    if stat.S_ISLNK(st.st_mode):
        return FileEntry(kind="symlink", mode=mode, link_target=os.readlink(path))
    if stat.S_ISDIR(st.st_mode):
        return FileEntry(kind="dir", mode=mode)
    if stat.S_ISREG(st.st_mode):
        return FileEntry(kind="file", mode=mode, sha256=sha256_file(path))
    if stat.S_ISSOCK(st.st_mode):
        return FileEntry(kind="socket", mode=mode)
    return FileEntry(kind="other", mode=mode)


def snapshot_tree(root: Path) -> dict[str, FileEntry]:
    """Snapshot every path under root with kind, permission bits, symlink target, and file SHA-256."""
    if root.is_symlink():
        raise ValueError("Refusing symlinked snapshot root")
    if not root.exists():
        return {}
    if not root.is_dir():
        raise ValueError("Snapshot root is not a directory")
    entries: dict[str, FileEntry] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        rel_dir = base.relative_to(root)
        for name in (*dirnames, *filenames):
            full = base / name
            rel = (rel_dir / name).as_posix() if rel_dir != Path(".") else name
            entries[rel] = _inspect_entry(full)
    return entries


def diff_tree(
    before: dict[str, FileEntry],
    after: dict[str, FileEntry],
    *,
    content_allowlist: dict[str, str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Return (added, removed, modified) relative paths.

    For paths in ``content_allowlist``, regular-file SHA-256 changes are allowed,
    but kind (e.g. swapping a file for a symlink), permission mode, and presence
    still must match exactly.
    """
    allowlist = content_allowlist or {}
    before_keys = set(before)
    after_keys = set(after)
    added = after_keys - before_keys
    removed = before_keys - after_keys
    modified: set[str] = set()
    for rel in before_keys & after_keys:
        prev = before[rel]
        curr = after[rel]
        if prev == curr:
            continue
        if (
            rel in allowlist
            and prev.kind == "file"
            and curr.kind == "file"
            and prev.mode == curr.mode
            and prev.link_target == curr.link_target
        ):
            continue
        modified.add(rel)
    return added, removed, modified


def parse_launchctl_labels(text: str) -> tuple[str, ...]:
    """Extract ALL service labels from `launchctl print gui/<uid>`.

    Excludes only macOS's exact transient LaunchServices app registrations
    (`application.bot.avibe.desktop.<digits>.<digits>`) for the running app bundle.
    """
    in_services = False
    labels: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not in_services:
            if stripped == "services = {":
                in_services = True
            continue
        if stripped == "}":
            break
        parts = stripped.split()
        if not parts:
            continue
        label = parts[-1]
        if not TRANSIENT_DESKTOP_LABEL_RE.fullmatch(label):
            labels.add(label)
    return tuple(sorted(labels))


def current_launchctl_labels() -> tuple[str, ...]:
    output = intel_smoke.command("/bin/launchctl", "print", f"gui/{os.getuid()}").decode("utf-8", errors="replace")
    return parse_launchctl_labels(output)


def real_user_launch_agents_dir() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / LAUNCH_AGENTS_REL


def protected_update_state(path: Path) -> dict[str, Any] | None:
    """Return protected fields of `state/update_state.json` (all keys except volatile timestamps)."""
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        return {"<invalid_update_state>": "not_regular_file"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {"<invalid_update_state>": "unreadable_json"}
    if not isinstance(data, dict):
        return {"<invalid_update_state>": "not_json_object"}
    return {key: value for key, value in sorted(data.items()) if key not in UPDATE_STATE_VOLATILE_KEYS}


def sqlite_core_state(db_path: Path) -> dict[str, str] | None:
    """Hash canonical row contents of core tables across main DB + committed WAL (read-only)."""
    if not db_path.exists() and not db_path.is_symlink():
        return None
    if db_path.is_symlink() or not db_path.is_file():
        return {"<invalid_sqlite>": "not_regular_file"}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
        present = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            if isinstance(row[0], str)
        }
        digests: dict[str, str] = {}
        for table in PROTECTED_SQLITE_TABLES:
            if table not in present:
                continue
            cursor = conn.execute(f'SELECT * FROM "{table}"')
            columns = [desc[0] for desc in (cursor.description or ())]
            rows = cursor.fetchall()
            if table == "state_meta" and "key" in columns:
                key_idx = columns.index("key")
                rows = [row for row in rows if row[key_idx] not in STATE_META_AMBIENT_KEYS]
            encoded_rows = sorted(
                json.dumps(
                    [cell.hex() if isinstance(cell, (bytes, bytearray, memoryview)) else cell for cell in row],
                    separators=(",", ":"),
                    ensure_ascii=True,
                )
                for row in rows
            )
            payload = json.dumps({"columns": columns, "rows": encoded_rows}, separators=(",", ":"), ensure_ascii=True)
            digests[table] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return digests
    except sqlite3.Error:
        return {"<invalid_sqlite>": "sqlite_error"}
    finally:
        if conn is not None:
            conn.close()


def take_snapshot(
    avibe_home: Path,
    launch_agents_dir: Path,
    *,
    real_launch_agents_dir: Path | None = None,
    real_launch_agents_override: dict[str, FileEntry] | None = None,
    launchctl_labels: tuple[str, ...] = (),
) -> AttachSnapshot:
    if real_launch_agents_override is not None:
        real_tree = dict(real_launch_agents_override)
    else:
        real_dir = real_launch_agents_dir if real_launch_agents_dir is not None else launch_agents_dir
        real_tree = snapshot_tree(real_dir)
    avibe_tree = snapshot_tree(avibe_home)
    return AttachSnapshot(
        service_pid=read_pid_file(avibe_home / "runtime" / "vibe.pid"),
        ui_pid=read_pid_file(avibe_home / "runtime" / "vibe-ui.pid"),
        avibe_tree=avibe_tree,
        config_sha256=sha256_file(avibe_home / "config" / "config.json"),
        launch_agents=snapshot_tree(launch_agents_dir),
        real_launch_agents=real_tree,
        launchctl_labels=launchctl_labels,
        sqlite_core_digests=sqlite_core_state(avibe_home / "state" / "vibe.sqlite"),
        update_state_protected=protected_update_state(avibe_home / "state" / "update_state.json"),
    )


def parse_bootstrap_records(text: str) -> list[tuple[str, dict[str, str]]]:
    records: list[tuple[str, dict[str, str]]] = []
    for line in text.splitlines():
        match = BOOTSTRAP_RECORD_RE.fullmatch(line)
        if not match:
            continue
        fields = {key: value for key, value in BOOTSTRAP_FIELD_RE.findall(match.group("fields"))}
        records.append((match.group("event"), fields))
    return records


def bootstrap_attach_complete(text: str) -> tuple[bool, list[str]]:
    records = parse_bootstrap_records(text)
    events = [event for event, _ in records]
    adopted_idx: int | None = None
    nav_idx: int | None = None
    for index, (event, fields) in enumerate(records):
        if event == "endpoint.fast_path.adopted" and adopted_idx is None:
            adopted_idx = index
        elif (
            adopted_idx is not None
            and event == "runtime.start.navigation"
            and fields.get("outcome") == "success"
            and nav_idx is None
        ):
            nav_idx = index
    return (adopted_idx is not None and nav_idx is not None), events


def _safe_rel_names(names: set[str], *, limit: int = 50) -> list[str]:
    result: list[str] = []
    for name in sorted(names)[:limit]:
        if not name.startswith("/") and ".." not in Path(name).parts and SAFE_REL_PATH_RE.fullmatch(name):
            result.append(name)
        else:
            result.append("<redacted>")
    return result


def is_unmanaged_ready(ready_payload: dict[str, Any]) -> bool:
    return (
        isinstance(ready_payload, dict)
        and ready_payload.get("product") == "avibe"
        and ready_payload.get("ready") is True
        and "desktop_runtime_id" not in ready_payload
        and "desktop_ui_runtime_id" not in ready_payload
    )


def match_ambient_creation_rule(rel: str, entry: FileEntry) -> str | None:
    """Return the reason string if a newly created path is a known service ambient entry."""
    if entry.kind == "symlink" or ".." in Path(rel).parts:
        return None
    for pattern, allowed_kinds, reason in AVIBE_AMBIENT_CREATION_PATTERNS:
        if entry.kind in allowed_kinds and pattern.fullmatch(rel):
            return reason
    return None


def match_ambient_content_rule(rel: str, prev: FileEntry, curr: FileEntry) -> str | None:
    """Return the reason string if an in-place content change is an allowlisted ambient write."""
    if prev.kind != "file" or curr.kind != "file" or prev.mode != curr.mode or prev.link_target != curr.link_target:
        return None
    if rel in AVIBE_CONTENT_MUTATION_ALLOWLIST:
        return AVIBE_CONTENT_MUTATION_ALLOWLIST[rel]
    return None


def classify_avibe_diff(
    before_tree: dict[str, FileEntry],
    after_tree: dict[str, FileEntry],
    *,
    control_tree: dict[str, FileEntry] | None = None,
) -> dict[str, Any]:
    """Classify every `~/.avibe` diff entry into control_explained, ambient_allowlisted, or unexplained.

    When `control_tree` is provided, Desktop-phase changes are computed directly
    from `diff_tree(control_tree, after_tree)` so:
    - a path present before, deleted during control, and recreated identically
      after Desktop appears in `desktop_added` and fails closed unless allowlisted;
    - a creation-only path (e.g. `runtime/ui-assets/files/*` or `.pyc`) rewritten
      after control appears in `desktop_modified` and fails closed because it is
      not in `AVIBE_CONTENT_MUTATION_ALLOWLIST`;
    - a content-allowlisted path updated after control is counted in
      `ambient_modified`, never misattributed to `control_explained`.

    Strict invariants (NEVER allowlisted):
    - `config/config.json` (bytes, kind, mode, presence)
    - any file kind change (e.g. swapping a regular file for a same-name symlink)
    - any permission mode change on an existing path
    - any removal during the Desktop phase (including control-created paths)
    - any non-ambient file under `config/` or any new top-level dir/file
    """
    base_tree = control_tree if control_tree is not None else before_tree
    desktop_added, desktop_removed, desktop_modified = diff_tree(base_tree, after_tree)

    control_explained_added: set[str] = set()
    control_explained_removed: set[str] = set()
    control_explained_modified: set[str] = set()
    if control_tree is not None:
        ctrl_added, ctrl_removed, ctrl_modified = diff_tree(before_tree, control_tree)
        # Only exact matches carried unchanged through the Desktop phase count
        # as control-explained; any further Desktop change is classified below.
        control_explained_added = {
            rel for rel in ctrl_added if rel not in desktop_removed and rel not in desktop_modified
        }
        control_explained_removed = {rel for rel in ctrl_removed if rel not in desktop_added}
        control_explained_modified = {
            rel for rel in ctrl_modified if rel not in desktop_removed and rel not in desktop_modified
        }

    ambient_added: dict[str, str] = {}
    ambient_modified: dict[str, str] = {}
    unexplained_added: set[str] = set()
    unexplained_removed: set[str] = set(desktop_removed)
    unexplained_modified: set[str] = set()

    for rel in sorted(desktop_added):
        curr = after_tree[rel]
        reason = match_ambient_creation_rule(rel, curr)
        if reason is not None:
            ambient_added[rel] = reason
        else:
            unexplained_added.add(rel)

    for rel in sorted(desktop_modified):
        prev = base_tree[rel]
        curr = after_tree[rel]
        if rel == "config/config.json":
            unexplained_modified.add(rel)
            continue
        if prev.kind != curr.kind or prev.mode != curr.mode or prev.link_target != curr.link_target:
            unexplained_modified.add(rel)
            continue
        reason = match_ambient_content_rule(rel, prev, curr)
        if reason is not None:
            ambient_modified[rel] = reason
        else:
            unexplained_modified.add(rel)

    return {
        "control_explained_counts": {
            "added": len(control_explained_added),
            "removed": len(control_explained_removed),
            "modified": len(control_explained_modified),
        },
        "control_explained_sample": _safe_rel_names(
            control_explained_added | control_explained_modified | control_explained_removed, limit=25
        ),
        "ambient_allowlisted_counts": {
            "added": len(ambient_added),
            "modified": len(ambient_modified),
        },
        "ambient_allowlisted_sample": _safe_rel_names(set(ambient_added) | set(ambient_modified), limit=25),
        "unexplained_counts": {
            "added": len(unexplained_added),
            "removed": len(unexplained_removed),
            "modified": len(unexplained_modified),
        },
        "unexplained_added": _safe_rel_names(unexplained_added),
        "unexplained_removed": _safe_rel_names(unexplained_removed),
        "unexplained_modified": _safe_rel_names(unexplained_modified),
        "_raw_unexplained": (unexplained_added, unexplained_removed, unexplained_modified),
    }


CONTROL_PROBE_TIMEOUT_SECONDS = 30.0
CONTROL_PROBE_RETRY_DELAY_SECONDS = 2.0


def local_http_get(path: str, *, timeout: float = 5.0) -> tuple[int, str, bytes]:
    """Direct loopback HTTP GET (no proxies, no redirects, bounded body)."""
    conn = HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        content_type = response.getheader("Content-Type", "")
        body = response.read(MAX_CONTROL_HTML_BYTES)
        return response.status, content_type, body
    except (OSError, HTTPException):
        return 0, "", b""
    finally:
        conn.close()


def _parse_json_object(body: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def run_control_probes(
    *,
    duration_seconds: float = 12.0,
    timeout_seconds: float = CONTROL_PROBE_TIMEOUT_SECONDS,
    retry_delay_seconds: float = CONTROL_PROBE_RETRY_DELAY_SECONDS,
) -> dict[str, dict[str, Any]]:
    """Exercise the script service via plain HTTP (no JS / no WebView) before Desktop opens.

    Gives each control endpoint a `timeout_seconds` (30s) budget, retries a transport
    failure (`status == 0`) ONCE after `retry_delay_seconds` (2s), and records each
    probe's `status`, elapsed `ms`, and `retried` flag (printing per-probe elapsed ms
    so slow endpoints are visible). Fails closed on 5xx or a second transport failure.
    """
    statuses: dict[str, dict[str, Any]] = {}
    for path in CONTROL_HTTP_PATHS:
        started = time.monotonic()
        retried = False
        status, content_type, body = local_http_get(path, timeout=timeout_seconds)
        if status == 0:
            retried = True
            if retry_delay_seconds > 0:
                time.sleep(retry_delay_seconds)
            status, content_type, body = local_http_get(path, timeout=timeout_seconds)
        elapsed_ms = round((time.monotonic() - started) * 1000)
        statuses[path] = {"status": status, "ms": elapsed_ms, "retried": retried}
        print(f"CONTROL_PROBE path={path} status={status} ms={elapsed_ms} retried={str(retried).lower()}")
        if path == "/":
            if not (
                status == 200
                and "text/html" in content_type.lower()
                and b'<div id="root"></div>' in body
                and b"<title>Avibe</title>" in body
            ):
                raise AttachAssertionError("control_root_invalid", {"probe_statuses": statuses})
        elif path == "/ready":
            payload = _parse_json_object(body) if status == 200 else None
            if payload is None or not is_unmanaged_ready(payload):
                raise AttachAssertionError("control_ready_invalid", {"probe_statuses": statuses})
        elif path == "/health":
            payload = _parse_json_object(body) if status == 200 else None
            if payload is None or payload.get("status") != "ok":
                raise AttachAssertionError("control_health_invalid", {"probe_statuses": statuses})
        elif status == 0 or status >= 500:
            raise AttachAssertionError("control_api_probe_failed", {"probe_statuses": statuses})

    deadline = time.monotonic() + duration_seconds
    while time.monotonic() < deadline:
        ready = intel_smoke.local_json("/ready")
        health = intel_smoke.local_json("/health")
        if not is_unmanaged_ready(ready):
            statuses["/ready"] = {"status": 0, "ms": 0, "retried": False}
            raise AttachAssertionError("control_ready_invalid", {"probe_statuses": statuses})
        if health.get("status") != "ok":
            statuses["/health"] = {"status": 0, "ms": 0, "retried": False}
            raise AttachAssertionError("control_health_invalid", {"probe_statuses": statuses})
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(3.0, remaining))
    return statuses


def render_diff_summary_markdown(evidence_data: dict[str, Any]) -> str:
    """Format a closed-field Markdown summary of ambient vs unexplained `~/.avibe` diffs."""
    diff = evidence_data.get("diff_summary") or {}
    cls = diff.get("diff_classification") or {}
    ctrl_counts = cls.get("control_explained_counts") or {}
    amb_counts = cls.get("ambient_allowlisted_counts") or {}
    unexplained_counts = cls.get("unexplained_counts") or {}
    unexplained_added = cls.get("unexplained_added") or []
    unexplained_removed = cls.get("unexplained_removed") or []
    unexplained_modified = cls.get("unexplained_modified") or []
    raw_u_added = unexplained_counts.get("added", len(unexplained_added))
    raw_u_removed = unexplained_counts.get("removed", len(unexplained_removed))
    raw_u_modified = unexplained_counts.get("modified", len(unexplained_modified))
    lines = [
        f"## Desktop first-open attach ({evidence_data.get('tag') or 'unknown'})",
        "",
        "| Bucket | Added | Removed | Modified | Sample paths |",
        "| --- | ---: | ---: | ---: | --- |",
        (
            f"| Control-explained (plain HTTP without Desktop) | {ctrl_counts.get('added', 0)} "
            f"| {ctrl_counts.get('removed', 0)} | {ctrl_counts.get('modified', 0)} "
            f"| {', '.join(cls.get('control_explained_sample') or ['none'])} |"
        ),
        (
            f"| Service ambient allowlisted | {amb_counts.get('added', 0)} "
            f"| 0 | {amb_counts.get('modified', 0)} "
            f"| {', '.join(cls.get('ambient_allowlisted_sample') or ['none'])} |"
        ),
        (
            f"| Unexplained (strict fail) | {raw_u_added} "
            f"| {raw_u_removed} | {raw_u_modified} "
            f"| {', '.join((*unexplained_added, *unexplained_removed, *unexplained_modified)[:25]) or 'none'} |"
        ),
    ]
    return "\n".join(lines) + "\n"


def _changed_sqlite_tables(before_digests: dict[str, str] | None, after_digests: dict[str, str] | None) -> list[str]:
    if before_digests is None and after_digests is None:
        return []
    if before_digests is None or after_digests is None:
        return ["<sqlite_presence_changed>"]
    keys = sorted(set(before_digests) | set(after_digests))
    return [key for key in keys if before_digests.get(key) != after_digests.get(key)]


def diff_real_launch_agents(
    before: dict[str, FileEntry],
    after: dict[str, FileEntry],
) -> tuple[set[str], set[str], set[str], list[str]]:
    """Diff the real runner user's `~/Library/LaunchAgents`, separating exact `hca.plist` ambient changes.

    `hca.plist` is GitHub Actions' macOS Hosted Compute Agent (runner image agent),
    not an Avibe LaunchAgent. Record any observed change to `hca.plist` in
    `runner_ambient` without failing, while keeping every other plist strict.
    """
    added, removed, modified = diff_tree(before, after)
    ambient: list[str] = []
    for name in sorted(RUNNER_AMBIENT_REAL_LAUNCH_AGENTS):
        if name in added:
            added.remove(name)
            ambient.append(f"added:{name}")
        if name in removed:
            removed.remove(name)
            ambient.append(f"removed:{name}")
        if name in modified:
            modified.remove(name)
            ambient.append(f"modified:{name}")
    return added, removed, modified, ambient


def _record_runner_ambient(evidence: Evidence, ambient: list[str]) -> None:
    if not ambient:
        return
    existing = evidence.data.get("runner_ambient")
    merged = sorted(set(existing if isinstance(existing, list) else ()) | set(ambient))
    evidence.data["runner_ambient"] = merged


def _assert_real_launch_agents_unchanged(
    evidence: Evidence,
    before: dict[str, FileEntry],
    real_launch_agents_dir: Path,
) -> None:
    added, removed, modified, ambient = diff_real_launch_agents(before, snapshot_tree(real_launch_agents_dir))
    _record_runner_ambient(evidence, ambient)
    if added or removed or modified:
        raise AttachAssertionError(
            "launch_agents_changed",
            {
                "added_launch_agents": _safe_rel_names(added),
                "removed_launch_agents": _safe_rel_names(removed),
                "modified_launch_agents": _safe_rel_names(modified),
                "runner_ambient": ambient,
            },
        )


def assert_attach_invariants(
    before: AttachSnapshot,
    after: AttachSnapshot,
    ready_payload: dict[str, Any],
    health_payload: dict[str, Any],
    bootstrap_log_text: str,
    *,
    control_after: AttachSnapshot | None = None,
    service_alive: bool = True,
    ui_alive: bool = True,
) -> dict[str, Any]:
    """Assert Desktop first-open adopted the script service without mutating it."""
    if (
        type(before.service_pid) is not int
        or type(before.ui_pid) is not int
        or before.service_pid <= 0
        or before.ui_pid <= 0
        or before.service_pid == before.ui_pid
        or HEX64_RE.fullmatch(before.config_sha256) is None
    ):
        raise AttachAssertionError("invalid_before_snapshot")

    bootstrap_ok, events = bootstrap_attach_complete(bootstrap_log_text)
    classified = classify_avibe_diff(
        before.avibe_tree,
        after.avibe_tree,
        control_tree=control_after.avibe_tree if control_after is not None else None,
    )
    unexplained_added, unexplained_removed, unexplained_modified = classified.pop("_raw_unexplained")
    added_agents, removed_agents, modified_agents = diff_tree(before.launch_agents, after.launch_agents)
    added_real_agents, removed_real_agents, modified_real_agents, runner_ambient = diff_real_launch_agents(
        before.real_launch_agents, after.real_launch_agents
    )
    added_launchctl = set(after.launchctl_labels) - set(before.launchctl_labels)
    removed_launchctl = set(before.launchctl_labels) - set(after.launchctl_labels)

    logical_baseline = control_after if control_after is not None else before
    sqlite_invalid = (
        (logical_baseline.sqlite_core_digests is not None and "<invalid_sqlite>" in logical_baseline.sqlite_core_digests)
        or (after.sqlite_core_digests is not None and "<invalid_sqlite>" in after.sqlite_core_digests)
    )
    update_state_invalid = (
        (logical_baseline.update_state_protected is not None and "<invalid_update_state>" in logical_baseline.update_state_protected)
        or (after.update_state_protected is not None and "<invalid_update_state>" in after.update_state_protected)
        or (before.update_state_protected is not None and "<invalid_update_state>" in before.update_state_protected)
    )
    changed_sqlite_tables = _changed_sqlite_tables(logical_baseline.sqlite_core_digests, after.sqlite_core_digests)
    update_state_unchanged = (
        not update_state_invalid
        and logical_baseline.update_state_protected == after.update_state_protected
        and (before.update_state_protected is None or before.update_state_protected == after.update_state_protected)
    )

    ready_ok = (
        isinstance(ready_payload, dict) and ready_payload.get("product") == "avibe" and ready_payload.get("ready") is True
    )
    ready_unmanaged = is_unmanaged_ready(ready_payload)
    health_ok = isinstance(health_payload, dict) and health_payload.get("status") == "ok"

    summary = {
        "bootstrap_ok": bootstrap_ok,
        "service_pid_unchanged": type(after.service_pid) is int and after.service_pid == before.service_pid,
        "ui_pid_unchanged": type(after.ui_pid) is int and after.ui_pid == before.ui_pid,
        "service_alive": service_alive,
        "ui_alive": ui_alive,
        "ready_unmanaged": ready_unmanaged,
        "health_ok": health_ok,
        "config_sha256_unchanged": after.config_sha256 == before.config_sha256,
        "sqlite_core_tables_changed": changed_sqlite_tables,
        "update_state_protected_unchanged": update_state_unchanged,
        "added_avibe_files": classified["unexplained_added"],
        "removed_avibe_files": classified["unexplained_removed"],
        "modified_avibe_entries": classified["unexplained_modified"],
        "diff_classification": classified,
        "added_launch_agents": _safe_rel_names(added_agents | added_real_agents),
        "removed_launch_agents": _safe_rel_names(removed_agents | removed_real_agents),
        "modified_launch_agents": _safe_rel_names(modified_agents | modified_real_agents),
        "runner_ambient": runner_ambient,
        "added_launchctl_labels": _safe_rel_names(added_launchctl),
        "removed_launchctl_labels": _safe_rel_names(removed_launchctl),
        "bootstrap_events": events[:30],
    }

    if not bootstrap_ok:
        raise AttachAssertionError("bootstrap_events_missing", summary)
    if type(after.service_pid) is not int or after.service_pid != before.service_pid:
        raise AttachAssertionError("service_pid_changed", summary)
    if type(after.ui_pid) is not int or after.ui_pid != before.ui_pid:
        raise AttachAssertionError("ui_pid_changed", summary)
    if not service_alive:
        raise AttachAssertionError("service_not_alive", summary)
    if not ui_alive:
        raise AttachAssertionError("ui_not_alive", summary)
    if not ready_ok:
        raise AttachAssertionError("ready_not_ready", summary)
    if not ready_unmanaged:
        raise AttachAssertionError("ready_has_desktop_runtime_id", summary)
    if not health_ok:
        raise AttachAssertionError("health_not_ok", summary)
    if after.config_sha256 != before.config_sha256:
        raise AttachAssertionError("config_sha256_changed", summary)
    if unexplained_added or unexplained_removed:
        raise AttachAssertionError("avibe_files_changed", summary)
    if unexplained_modified:
        raise AttachAssertionError("avibe_entries_modified", summary)
    if sqlite_invalid or changed_sqlite_tables:
        raise AttachAssertionError("sqlite_core_state_changed", summary)
    if not update_state_unchanged:
        raise AttachAssertionError("update_state_protected_changed", summary)
    if (
        added_agents
        or removed_agents
        or modified_agents
        or added_real_agents
        or removed_real_agents
        or modified_real_agents
    ):
        raise AttachAssertionError("launch_agents_changed", summary)
    if added_launchctl or removed_launchctl:
        raise AttachAssertionError("launchctl_labels_changed", summary)
    return summary


def assert_post_quit_alive(
    before: AttachSnapshot,
    post_quit_service_pid: int,
    post_quit_ui_pid: int,
    *,
    service_alive: bool,
    ui_alive: bool,
    ready_payload: dict[str, Any],
    health_payload: dict[str, Any],
) -> None:
    """Assert quitting Desktop left the script-installed service alive and unmanaged."""
    if type(post_quit_service_pid) is not int or post_quit_service_pid != before.service_pid:
        raise AttachAssertionError("service_pid_changed_after_quit")
    if type(post_quit_ui_pid) is not int or post_quit_ui_pid != before.ui_pid:
        raise AttachAssertionError("ui_pid_changed_after_quit")
    if not service_alive:
        raise AttachAssertionError("service_not_alive_after_quit")
    if not ui_alive:
        raise AttachAssertionError("ui_not_alive_after_quit")
    if not (
        isinstance(ready_payload, dict) and ready_payload.get("product") == "avibe" and ready_payload.get("ready") is True
    ):
        raise AttachAssertionError("ready_not_ready_after_quit")
    if not is_unmanaged_ready(ready_payload):
        raise AttachAssertionError("ready_has_desktop_runtime_id_after_quit")
    if not (isinstance(health_payload, dict) and health_payload.get("status") == "ok"):
        raise AttachAssertionError("health_not_ok_after_quit")


def request_appkit_quit(pid: int, *, expected_bundle_id: str = DESKTOP_BUNDLE_ID) -> bool:
    """Invoke `-[NSRunningApplication terminate]` directly via libobjc for one exact PID.

    Uses ctypes + typed `objc_msgSend` signatures rather than JXA so the selector
    invocation is explicit and unambiguous (in JXA, zero-arg ObjC methods are
    bridged as getters and calling `app.terminate()` throws TypeError).
    """
    if type(pid) is not int or pid <= 0:
        raise ValueError("Invalid PID for AppKit quit")
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.objc_autoreleasePoolPush.argtypes = []
    objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
    objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
    objc.objc_autoreleasePoolPop.restype = None

    msg_id_int = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32)(
        ("objc_msgSend", objc)
    )
    msg_id = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_cstr = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

    pool = objc.objc_autoreleasePoolPush()
    try:
        cls = objc.objc_getClass(b"NSRunningApplication")
        if not cls:
            return False
        app = msg_id_int(cls, objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"), pid)
        if not app:
            return False
        bundle_obj = msg_id(app, objc.sel_registerName(b"bundleIdentifier"))
        if not bundle_obj:
            return False
        bundle_bytes = msg_cstr(bundle_obj, objc.sel_registerName(b"UTF8String"))
        if bundle_bytes != expected_bundle_id.encode("ascii"):
            return False
        return bool(msg_bool(app, objc.sel_registerName(b"terminate")))
    finally:
        objc.objc_autoreleasePoolPop(pool)


def parse_ps_pgid_entries(ps_output: str, pgid: int) -> dict[int, str]:
    """Parse `/bin/ps -axo pid=,pgid=,lstart=` into `{pid: lstart}` for members of `pgid`."""
    if type(pgid) is not int or pgid <= 0:
        return {}
    members: dict[int, str] = {}
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        pid_str, pgrp_str, lstart = parts
        if re.fullmatch(r"[1-9][0-9]*", pid_str) and re.fullmatch(r"[1-9][0-9]*", pgrp_str) and lstart.strip():
            if int(pgrp_str) == pgid:
                members[int(pid_str)] = " ".join(lstart.split())
    return members


def pgid_member_entries(pgid: int) -> dict[int, str]:
    if type(pgid) is not int or pgid <= 0:
        return {}
    output = intel_smoke.command("/bin/ps", "-axo", "pid=,pgid=,lstart=").decode("utf-8", errors="replace")
    return parse_ps_pgid_entries(output, pgid)


def _pgid_owned_by_launch(
    proc: subprocess.Popen[bytes] | None,
    pgid: int,
    current_entries: dict[int, str],
    known_members: dict[int, str],
) -> bool:
    if proc is not None and proc.poll() is None and proc.pid == pgid:
        return True
    return any(known_members.get(pid) == lstart for pid, lstart in current_entries.items())


def wait_for_empty_process_group(pgid: int, *, timeout: float = 10.0) -> dict[int, str]:
    """Wait up to `timeout` for `pgid` to empty; returns any remaining `{pid: lstart}`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = pgid_member_entries(pgid)
        if not remaining:
            return {}
        time.sleep(0.25)
    return pgid_member_entries(pgid)


def cleanup_app_process_group(
    proc: subprocess.Popen[bytes] | None,
    pgid: int | None,
    known_members: dict[int, str] | None = None,
    *,
    timeout: float = 10.0,
) -> None:
    """Terminate and reap the app and verified descendants in its dedicated process group.

    Refuses to signal `pgid` after `proc` has exited unless at least one live member
    matches a recorded `(pid, lstart)` from this launch, preventing signals to a
    reused PGID.
    """
    if pgid is None:
        return
    recorded = dict(known_members or {})

    def _signal_verified(sig: int) -> bool:
        current = pgid_member_entries(pgid)
        if not current and (proc is None or proc.poll() is not None):
            return False
        if not _pgid_owned_by_launch(proc, pgid, current, recorded):
            raise AttachAssertionError("app_pgid_reused_refused_signal")
        recorded.update(current)
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return False
        return True

    if (proc is not None and proc.poll() is None) or pgid_member_entries(pgid):
        if _signal_verified(signal.SIGTERM):
            if proc is not None and proc.poll() is None:
                try:
                    proc.wait(timeout=min(5.0, timeout))
                except subprocess.TimeoutExpired:
                    pass
            remaining = wait_for_empty_process_group(pgid, timeout=min(3.0, timeout))
            if remaining or (proc is not None and proc.poll() is None):
                if _signal_verified(signal.SIGKILL):
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass

    remaining = wait_for_empty_process_group(pgid, timeout=timeout)
    if remaining:
        if _pgid_owned_by_launch(proc, pgid, remaining, recorded):
            raise AttachAssertionError("app_descendants_remain")
        raise AttachAssertionError("app_pgid_reused_refused_signal")


def quit_app_gracefully(
    proc: subprocess.Popen[bytes],
    pgid: int,
    known_members: dict[int, str],
    *,
    timeout: float = 30.0,
) -> None:
    """Request a normal AppKit quit for this exact child and require clean exit 0 + empty group."""
    if proc.poll() is not None:
        raise AttachAssertionError("app_exited_before_quit")
    known_members.update(pgid_member_entries(pgid))
    if not request_appkit_quit(proc.pid, expected_bundle_id=DESKTOP_BUNDLE_ID):
        raise AttachAssertionError("app_quit_request_failed")
    try:
        exit_code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AttachAssertionError("app_quit_timeout") from exc
    if exit_code != 0:
        raise AttachAssertionError(f"app_quit_exit_{exit_code}")
    remaining = wait_for_empty_process_group(pgid, timeout=10.0)
    if remaining:
        if _pgid_owned_by_launch(proc, pgid, remaining, known_members):
            raise AttachAssertionError("app_descendants_remain")
        raise AttachAssertionError("app_pgid_reused_refused_signal")


def _isolated_envs(
    root: Path,
    *,
    uv_cache: Path | None = None,
    uv_python: Path | None = None,
) -> tuple[Path, Path, Path, Path, dict[str, str], dict[str, str]]:
    home = root / "h"
    avibe_home = home / ".avibe"
    bin_dir = home / ".local" / "bin"
    launch_agents = home / LAUNCH_AGENTS_REL
    tmp_dir = root / "t"
    xdg_config = home / ".config"
    xdg_cache = home / ".cache"
    xdg_data = home / ".local" / "share"
    xdg_state = home / ".local" / "state"
    resolved_uv_cache = uv_cache or (root / "uv-cache")
    resolved_uv_python = uv_python or (root / "uv-python")

    for directory in (
        home, bin_dir, launch_agents, tmp_dir,
        xdg_config, xdg_cache, xdg_data, xdg_state,
        resolved_uv_cache, resolved_uv_python,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    base = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "LOGNAME", "USER") if key in os.environ}
    base_path = base.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    isolated_path = os.pathsep.join([str(bin_dir), base_path])

    desktop_env = {
        **base,
        "PATH": isolated_path,
        "HOME": str(home),
        "CFFIXED_USER_HOME": str(home),
        "AVIBE_HOME": str(avibe_home),
        "TMPDIR": str(tmp_dir),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_CACHE_HOME": str(xdg_cache),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_STATE_HOME": str(xdg_state),
    }
    service_env = {
        **desktop_env,
        "UV_CACHE_DIR": str(resolved_uv_cache),
        "UV_PYTHON_INSTALL_DIR": str(resolved_uv_python),
        "VIBE_INSTALL_SKIP_NODE": "1",
        "VIBE_INSTALL_SKIP_SHOW_RUNTIME": "1",
        "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
        "VIBE_INSTALL_SKIP_ASKILL": "1",
        "VIBE_ASKILL_AUTO_UPDATE": "0",
        "VIBE_INSTALL_SKIP_TMUX": "1",
        "VIBE_INSTALL_SKIP_AVAULT": "1",
        "VIBE_SHOW_RUNTIME_OFFLINE": "1",
        "VIBE_MODEL_HUB_ENGINE_OFFLINE": "1",
        "VIBE_TMUX_OFFLINE": "1",
        "VIBE_GIT_OFFLINE": "1",
        "AVIBE_MODELS_DEV_URL": "http://127.0.0.1:1/disabled",
        "AVIBE_BACKEND_MODEL_CATALOG_URL": "http://127.0.0.1:1/disabled",
        "AVIBE_UPDATE_METADATA_URL": "http://127.0.0.1:1/disabled",
        "AVIBE_RELEASE_INDEX_URL": "http://127.0.0.1:1/disabled",
    }
    return home, avibe_home, bin_dir, launch_agents, service_env, desktop_env


def _snapshots_settled_equal(prev: AttachSnapshot, curr: AttachSnapshot) -> bool:
    if (
        prev.service_pid != curr.service_pid
        or prev.ui_pid != curr.ui_pid
        or prev.config_sha256 != curr.config_sha256
        or prev.launchctl_labels != curr.launchctl_labels
        or prev.sqlite_core_digests != curr.sqlite_core_digests
        or prev.update_state_protected != curr.update_state_protected
    ):
        return False
    avibe_diff = diff_tree(prev.avibe_tree, curr.avibe_tree, content_allowlist=AVIBE_CONTENT_MUTATION_ALLOWLIST)
    agents_diff = diff_tree(prev.launch_agents, curr.launch_agents)
    real_added, real_removed, real_modified, _ = diff_real_launch_agents(
        prev.real_launch_agents, curr.real_launch_agents
    )
    return not any(avibe_diff) and not any(agents_diff) and not (real_added or real_removed or real_modified)


def _settled_before_snapshot(
    avibe_home: Path,
    launch_agents: Path,
    pre_install_real_launch_agents: dict[str, FileEntry],
    pre_install_launchctl_labels: tuple[str, ...],
    *,
    timeout: float = 30.0,
) -> AttachSnapshot:
    deadline = time.monotonic() + timeout
    previous: AttachSnapshot | None = None
    stable_ticks = 0
    while time.monotonic() < deadline:
        try:
            current = take_snapshot(
                avibe_home,
                launch_agents,
                real_launch_agents_override=pre_install_real_launch_agents,
                launchctl_labels=pre_install_launchctl_labels,
            )
        except ValueError:
            previous = None
            stable_ticks = 0
            time.sleep(1)
            continue
        if (
            previous is not None
            and _snapshots_settled_equal(previous, current)
            and pid_alive(current.service_pid)
            and pid_alive(current.ui_pid)
            and current.service_pid != current.ui_pid
        ):
            stable_ticks += 1
            if stable_ticks >= 2:
                return current
        else:
            previous = current
            stable_ticks = 0
        time.sleep(1)
    raise AttachAssertionError("before_snapshot_unstable")


def _detach_dmg(mount: Path) -> None:
    try:
        intel_smoke.command("/usr/bin/hdiutil", "detach", mount)
    except subprocess.CalledProcessError:
        intel_smoke.command("/usr/bin/hdiutil", "detach", "-force", mount)


def _load_case_d():
    try:
        from scripts import smoke_desktop_case_d as case_d
    except ImportError:  # pragma: no cover - direct invocation from scripts/
        import smoke_desktop_case_d as case_d  # type: ignore[no-redef]
    return case_d


def _load_matrix():
    try:
        from scripts import smoke_desktop_migration_matrix as matrix
    except ImportError:  # pragma: no cover - direct invocation from scripts/
        import smoke_desktop_migration_matrix as matrix  # type: ignore[no-redef]
    return matrix


def _load_migration_smoke():
    try:
        from scripts import smoke_desktop_migration_smoke as migration_smoke
    except ImportError:  # pragma: no cover - direct invocation from scripts/
        import smoke_desktop_migration_smoke as migration_smoke  # type: ignore[no-redef]
    return migration_smoke


def _load_rc8_proof():
    try:
        from scripts import smoke_desktop_rc8_proof as rc8_proof
    except ImportError:  # pragma: no cover - direct invocation from scripts/
        import smoke_desktop_rc8_proof as rc8_proof  # type: ignore[no-redef]
    return rc8_proof


def _verify_extracted_app(
    dmg: Path,
    desktop_version: str,
    attribute: str,
    extract_root: Path,
    evidence: Evidence | None,
) -> tuple[Path, Path, dict[str, Any]]:
    @contextmanager
    def _maybe_stage(name: str):
        if evidence is not None:
            with evidence.stage(name):
                yield
        else:
            yield

    mount = extract_root / "mount"
    mount.mkdir(parents=True, exist_ok=True)
    app = extract_root / "Avibe.app"
    with _maybe_stage("app_install"):
        intel_smoke.command(
            "/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount, dmg
        )
        try:
            intel_smoke.command("/usr/bin/ditto", mount / "Avibe.app", app, timeout=90)
        finally:
            _detach_dmg(mount)
    with _maybe_stage("app_signature"):
        intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", app, timeout=90)
    with _maybe_stage("app_notarization"):
        intel_smoke.quarantine(app, attribute)
        intel_smoke.notarized(app, "exec")
    with _maybe_stage("quarantine"):
        intel_smoke.require(
            intel_smoke.command("/usr/bin/xattr", "-p", "com.apple.quarantine", app).strip() == attribute.encode()
        )
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    intel_smoke.require(info.get("CFBundleIdentifier") == DESKTOP_BUNDLE_ID)
    intel_smoke.require(info.get("CFBundleShortVersionString") == desktop_version)
    executable = info.get("CFBundleExecutable", "")
    intel_smoke.require(isinstance(executable, str) and re.fullmatch(r"[A-Za-z0-9_-]+", executable) is not None)
    binary = app / "Contents/MacOS" / executable
    intel_smoke.require(intel_smoke.command("/usr/bin/lipo", "-archs", binary).strip() == b"arm64")
    manifest = json.loads((app / "Contents/Resources/runtime/runtime-manifest.json").read_bytes())
    intel_smoke.require(HEX64_RE.fullmatch(str(manifest.get("archive_sha256", ""))) is not None)
    return app, binary, manifest


def _extract_and_verify_app(
    dmg: Path,
    desktop_version: str,
    attribute: str,
    root: Path,
    evidence: Evidence,
) -> tuple[Path, Path, dict[str, Any]]:
    return _verify_extracted_app(dmg, desktop_version, attribute, root, evidence)


def _matrix_cases_for_mode(mode: str) -> tuple[str, ...]:
    mapping = {
        "case_a": ("A",),
        "case_b": ("B",),
        "case_c": ("C",),
        "case_e": ("E",),
        "cases_a_e": ("A", "B", "C", "E"),
        "cases_a_e_with_d": ("A", "B", "C", "E"),
    }
    return mapping.get(mode, ())


def run(evidence: Evidence, root: Path) -> None:
    # Pop GitHub tokens out of os.environ immediately so NO child subprocess
    # (curl, codesign, spctl, hdiutil, ditto, ps, lsof, install.sh, vibe, Avibe.app)
    # ever inherits them; pass `api_token` only to `github_api_json`.
    api_token = (os.environ.pop("GITHUB_TOKEN", "") or "").strip()
    os.environ.pop("GH_TOKEN", None)
    case_d = _load_case_d()
    tag = os.environ.get("RELEASE_TAG", "")
    raw_mode = os.environ.get("ATTACH_MODE", "auto")
    upgrade_tag = os.environ.get("UPGRADE_RELEASE_TAG", "").strip()
    raw_long_gap = os.environ.get("LONG_GAP_SECONDS", "90")
    raw_post_poll = os.environ.get("POST_GAP_POLL_SECONDS", "60")
    with evidence.stage("admission"):
        intel_smoke.require(
            os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("GITHUB_REPOSITORY") == REPO
            and platform.system() == "Darwin"
            and platform.machine() == "arm64"
        )
        event = os.environ.get("GITHUB_EVENT_NAME", "")
        desktop_version, package_version = validate_release_tag(tag, event)
        mode = case_d.resolve_mode(raw_mode, upgrade_tag)
        long_gap_seconds = case_d.parse_bounded_int(
            raw_long_gap, default=90, minimum=15, maximum=300, name="long_gap_seconds"
        )
        post_gap_poll_seconds = case_d.parse_bounded_int(
            raw_post_poll, default=60, minimum=10, maximum=180, name="post_gap_poll_seconds"
        )
        upgrade_desktop_version = ""
        upgrade_package_version = ""
        needs_second_tag = mode in case_d.SECOND_TAG_REQUIRED_MODES
        if needs_second_tag:
            upgrade_desktop_version, upgrade_package_version = validate_release_tag(upgrade_tag, event)
            intel_smoke.require(upgrade_tag != tag)
        evidence.data["tag"] = tag
        evidence.data["mode"] = mode
        evidence.data["upgrade_tag"] = upgrade_tag or None
        evidence.data["desktop_version"] = desktop_version
        evidence.data["package_version"] = package_version

    real_launch_agents = real_user_launch_agents_dir()
    with evidence.stage("gui_session"):
        intel_smoke.require(os.getuid() != 0 and Path("/dev/console").stat().st_uid == os.getuid())
        # Capture the immutable host LaunchAgents and gui/<uid> launchd label
        # baseline BEFORE downloading/running install.sh, vibe start, or Desktop.
        pre_install_real_launch_agents = snapshot_tree(real_launch_agents)
        pre_install_launchctl_labels = current_launchctl_labels()
        intel_smoke.require(not intel_smoke.occupied())

    downloads = root / "dl"
    downloads.mkdir()
    with evidence.stage("wheel_verify"):
        wheel = verified_wheel(tag, package_version, downloads, token=api_token)
    upgrade_wheel: Path | None = None
    if needs_second_tag:
        with evidence.stage("upgrade_wheel_verify"):
            upgrade_wheel = verified_wheel(upgrade_tag, upgrade_package_version, downloads, token=api_token)
    with evidence.stage("signed_checksums"):
        dmg_digest = signed_digest_for_tag(tag, ARM, downloads, token=api_token)
    with evidence.stage("dmg_checksum"):
        dmg = intel_smoke.verified_dmg(tag, ARM, dmg_digest, downloads)

    attribute = f"0081;{int(time.time()):x};Safari;"
    with evidence.stage("dmg_signature"):
        intel_smoke.quarantine(dmg, attribute)
        intel_smoke.command("/usr/bin/codesign", "--verify", "--strict", dmg)
    with evidence.stage("dmg_notarization"):
        intel_smoke.require(intel_smoke.command("/usr/sbin/spctl", "--status").strip() == b"assessments enabled")
        intel_smoke.notarized(dmg, "open")

    app, binary, manifest = _extract_and_verify_app(dmg, desktop_version, attribute, root, evidence)

    peer_app_tuple: tuple[Path, Path, dict[str, Any]] | None = None
    selected_matrix_cases = _matrix_cases_for_mode(mode)
    if "C" in selected_matrix_cases or mode in {"rc8_proof", "rc8_migration_rows"}:
        peer_dl = root / "dl-peer"
        peer_dl.mkdir()
        peer_extract = root / "peer-app"
        peer_extract.mkdir()
        with evidence.stage("peer_dmg_verify"):
            peer_digest = signed_digest_for_tag(upgrade_tag, ARM, peer_dl, token=api_token)
            peer_dmg = intel_smoke.verified_dmg(upgrade_tag, ARM, peer_digest, peer_dl)
            intel_smoke.quarantine(peer_dmg, attribute)
            intel_smoke.command("/usr/bin/codesign", "--verify", "--strict", peer_dmg)
            intel_smoke.notarized(peer_dmg, "open")
            peer_app_tuple = _verify_extracted_app(peer_dmg, upgrade_desktop_version, attribute, peer_extract, None)

    if mode in {"first_open", "all"}:
        home, avibe_home, bin_dir, launch_agents, service_env, desktop_env = _isolated_envs(root)
        vibe_bin = bin_dir / "vibe"
        app_proc: subprocess.Popen[bytes] | None = None
        app_pgid: int | None = None
        app_known_members: dict[int, str] = {}
        service_started = False
        service_stopped = False

        try:
            with evidence.stage("script_install"):
                intel_smoke.require(INSTALL_SCRIPT.is_file())
                install_env = {**service_env, "AVIBE_INSTALL_PACKAGE_SPEC": str(wheel)}
                result = subprocess.run(
                    ["/bin/bash", str(INSTALL_SCRIPT)],
                    cwd=root,
                    env=install_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=300,
                    check=False,
                )
                if result.returncode != 0:
                    evidence.data["failure_reason"] = f"install_exit_{result.returncode}"
                    raise ValueError("install.sh failed")
                intel_smoke.require(
                    vibe_bin.is_file()
                    and os.access(vibe_bin, os.X_OK)
                    and vibe_bin.resolve().is_relative_to(avibe_home.resolve())
                )

            with evidence.stage("script_start"):
                service_started = True
                start_result = subprocess.run(
                    [str(vibe_bin), "start", "--no-open-browser"],
                    cwd=root,
                    env=service_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
                if start_result.returncode != 0:
                    evidence.data["failure_reason"] = f"script_start_exit_{start_result.returncode}"
                    raise ValueError("vibe start failed")

                def script_ready() -> bool:
                    return (
                        is_unmanaged_ready(intel_smoke.local_json("/ready"))
                        and intel_smoke.local_json("/health").get("status") == "ok"
                    )

                intel_smoke.wait_for(script_ready, 90)

            with evidence.stage("before_snapshot"):
                before = _settled_before_snapshot(
                    avibe_home,
                    launch_agents,
                    pre_install_real_launch_agents,
                    pre_install_launchctl_labels,
                )
                evidence.data["before_counts"] = {
                    "avibe_files": len(before.avibe_tree),
                    "launch_agents": len(before.launch_agents),
                    "real_launch_agents": len(before.real_launch_agents),
                    "launchctl_labels": len(before.launchctl_labels),
                }

            with evidence.stage("control_phase"):
                try:
                    control_http_statuses = run_control_probes()
                except AttachAssertionError as exc:
                    if "probe_statuses" in exc.details:
                        evidence.data["control_counts"] = {"probe_statuses": exc.details["probe_statuses"]}
                    raise
                control_after = take_snapshot(
                    avibe_home,
                    launch_agents,
                    real_launch_agents_dir=real_launch_agents,
                    launchctl_labels=current_launchctl_labels(),
                )
                intel_smoke.require(
                    control_after.service_pid == before.service_pid
                    and control_after.ui_pid == before.ui_pid
                    and control_after.config_sha256 == before.config_sha256
                )
                ctrl_added, ctrl_removed, ctrl_modified = diff_tree(before.avibe_tree, control_after.avibe_tree)
                evidence.data["control_counts"] = {
                    "avibe_files": len(control_after.avibe_tree),
                    "added_during_control": len(ctrl_added),
                    "removed_during_control": len(ctrl_removed),
                    "modified_during_control": len(ctrl_modified),
                    "probe_statuses": control_http_statuses,
                }

            with evidence.stage("app_launch"):
                try:
                    app_proc = subprocess.Popen(
                        [binary],
                        env=desktop_env,
                        cwd=root,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    app_pgid = app_proc.pid
                    app_known_members.update(pgid_member_entries(app_pgid))
                except PermissionError:
                    evidence.data["failure_reason"] = "exec_permission_denied"
                    raise
                except OSError:
                    evidence.data["failure_reason"] = "exec_failed"
                    raise

            bootstrap_log = home / BOOTSTRAP_LOG_REL
            bootstrap_text = ""

            def bootstrap_done() -> bool:
                nonlocal bootstrap_text
                assert app_proc is not None
                status = app_proc.poll()
                if status is not None:
                    evidence.data["failure_reason"] = "app_signaled" if status < 0 else "app_exited"
                    raise ValueError("Desktop app exited before bootstrap completed")
                if not bootstrap_log.is_file() or bootstrap_log.is_symlink():
                    return False
                bootstrap_text = bootstrap_log.read_text(encoding="utf-8", errors="replace")
                complete, events = bootstrap_attach_complete(bootstrap_text)
                evidence.data["bootstrap_events"] = events[:30]
                return complete

            with evidence.stage("bootstrap_attach"):
                try:
                    intel_smoke.wait_for(bootstrap_done, 180)
                except TimeoutError:
                    evidence.data["failure_reason"] = "bootstrap_timeout"
                    raise
                time.sleep(2)
                intel_smoke.require(app_proc is not None and app_proc.poll() is None)

            with evidence.stage("attach_assertions"):
                intel_smoke.require(bootstrap_log.is_file() and not bootstrap_log.is_symlink())
                assert app_pgid is not None
                app_known_members.update(pgid_member_entries(app_pgid))
                bootstrap_text = bootstrap_log.read_text(encoding="utf-8", errors="replace")
                _, latest_events = bootstrap_attach_complete(bootstrap_text)
                evidence.data["bootstrap_events"] = latest_events[:30]
                after = take_snapshot(
                    avibe_home,
                    launch_agents,
                    real_launch_agents_dir=real_launch_agents,
                    launchctl_labels=current_launchctl_labels(),
                )
                evidence.data["after_counts"] = {
                    "avibe_files": len(after.avibe_tree),
                    "launch_agents": len(after.launch_agents),
                    "real_launch_agents": len(after.real_launch_agents),
                    "launchctl_labels": len(after.launchctl_labels),
                }
                summary = assert_attach_invariants(
                    before,
                    after,
                    intel_smoke.local_json("/ready"),
                    intel_smoke.local_json("/health"),
                    bootstrap_text,
                    control_after=control_after,
                    service_alive=pid_alive(before.service_pid),
                    ui_alive=pid_alive(before.ui_pid),
                )
                evidence.data["diff_summary"] = summary

            with evidence.stage("app_quit"):
                intel_smoke.require(app_proc is not None and app_pgid is not None)
                assert app_proc is not None and app_pgid is not None
                quit_app_gracefully(app_proc, app_pgid, app_known_members)

            with evidence.stage("service_alive_after_quit"):
                time.sleep(2)
                assert_post_quit_alive(
                    before,
                    read_pid_file(avibe_home / "runtime" / "vibe.pid"),
                    read_pid_file(avibe_home / "runtime" / "vibe-ui.pid"),
                    service_alive=pid_alive(before.service_pid),
                    ui_alive=pid_alive(before.ui_pid),
                    ready_payload=intel_smoke.local_json("/ready"),
                    health_payload=intel_smoke.local_json("/health"),
                )

            with evidence.stage("script_stop"):
                subprocess.run(
                    [str(vibe_bin), "stop"],
                    cwd=root,
                    env=service_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=60,
                )
                service_stopped = True
                intel_smoke.wait_for(
                    lambda: not intel_smoke.occupied() and not pid_alive(before.service_pid) and not pid_alive(before.ui_pid),
                    30,
                )
                # Re-verify the immutable pre-install real LaunchAgents and gui/<uid>
                # launchd labels remain unchanged after full teardown.
                _assert_real_launch_agents_unchanged(evidence, pre_install_real_launch_agents, real_launch_agents)
                if current_launchctl_labels() != pre_install_launchctl_labels:
                    raise AttachAssertionError("launchctl_labels_changed")
        finally:
            cleanup_error: BaseException | None = None
            try:
                cleanup_app_process_group(app_proc, app_pgid, app_known_members)
            except BaseException as exc:
                cleanup_error = exc
            if service_started and not service_stopped and vibe_bin.is_file():
                subprocess.run(
                    [str(vibe_bin), "stop"],
                    cwd=root,
                    env=service_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
            if cleanup_error is not None:
                if not evidence.data["failure_reason"] and isinstance(cleanup_error, AttachAssertionError):
                    evidence.data["failure_reason"] = cleanup_error.reason
                raise cleanup_error

    deferred_matrix_error: BaseException | None = None
    if selected_matrix_cases:
        matrix = _load_matrix()
        main_bundle = matrix.VerifiedReleaseBundle(
            tag=tag,
            desktop_version=desktop_version,
            package_version=package_version,
            wheel=wheel,
            app=app,
            binary=binary,
            manifest=manifest,
        )
        peer_bundle = None
        if peer_app_tuple is not None:
            assert upgrade_wheel is not None
            peer_bundle = matrix.VerifiedReleaseBundle(
                tag=upgrade_tag,
                desktop_version=upgrade_desktop_version,
                package_version=upgrade_package_version,
                wheel=upgrade_wheel,
                app=peer_app_tuple[0],
                binary=peer_app_tuple[1],
                manifest=peer_app_tuple[2],
            )
        try:
            matrix.run_migration_matrix(
                evidence=evidence,
                root=root,
                selected_cases=selected_matrix_cases,
                main_bundle=main_bundle,
                peer_bundle=peer_bundle,
                real_launch_agents=real_launch_agents,
                pre_install_real_launch_agents=pre_install_real_launch_agents,
                pre_install_launchctl_labels=pre_install_launchctl_labels,
            )
        except Exception as exc:
            if mode == "cases_a_e_with_d":
                deferred_matrix_error = exc
            else:
                raise
        _assert_real_launch_agents_unchanged(evidence, pre_install_real_launch_agents, real_launch_agents)
        if current_launchctl_labels() != pre_install_launchctl_labels:
            raise AttachAssertionError("launchctl_labels_changed")

    if mode in {"case_d", "case_d_retry", "all", "cases_a_e_with_d"}:
        assert upgrade_wheel is not None
        case_d.run_case_d(
            evidence=evidence,
            root=root,
            tag=tag,
            desktop_version=desktop_version,
            package_version=package_version,
            upgrade_tag=upgrade_tag,
            upgrade_package_version=upgrade_package_version,
            initial_wheel=wheel,
            upgrade_wheel=upgrade_wheel,
            app=app,
            binary=binary,
            manifest=manifest,
            long_gap_seconds=long_gap_seconds,
            post_gap_poll_seconds=post_gap_poll_seconds,
            include_retry_variant=(mode == "case_d_retry"),
        )
        _assert_real_launch_agents_unchanged(evidence, pre_install_real_launch_agents, real_launch_agents)
        if current_launchctl_labels() != pre_install_launchctl_labels:
            raise AttachAssertionError("launchctl_labels_changed")

    if mode == "migration_smoke":
        matrix = _load_matrix()
        mig_smoke = _load_migration_smoke()
        main_bundle = matrix.VerifiedReleaseBundle(
            tag=tag,
            desktop_version=desktop_version,
            package_version=package_version,
            wheel=wheel,
            app=app,
            binary=binary,
            manifest=manifest,
        )
        mig_smoke.run_migration_smoke(
            evidence=evidence,
            root=root,
            main_bundle=main_bundle,
            real_launch_agents=real_launch_agents,
            pre_install_real_launch_agents=pre_install_real_launch_agents,
            pre_install_launchctl_labels=pre_install_launchctl_labels,
        )
        _assert_real_launch_agents_unchanged(evidence, pre_install_real_launch_agents, real_launch_agents)
        if current_launchctl_labels() != pre_install_launchctl_labels:
            raise AttachAssertionError("launchctl_labels_changed")

    if mode in {"rc8_proof", "rc8_migration_rows"}:
        intel_smoke.require(upgrade_wheel is not None and peer_app_tuple is not None)
        assert upgrade_wheel is not None and peer_app_tuple is not None
        matrix = _load_matrix()
        rc8_proof = _load_rc8_proof()
        main_bundle = matrix.VerifiedReleaseBundle(
            tag=tag,
            desktop_version=desktop_version,
            package_version=package_version,
            wheel=wheel,
            app=app,
            binary=binary,
            manifest=manifest,
        )
        peer_bundle = matrix.VerifiedReleaseBundle(
            tag=upgrade_tag,
            desktop_version=upgrade_desktop_version,
            package_version=upgrade_package_version,
            wheel=upgrade_wheel,
            app=peer_app_tuple[0],
            binary=peer_app_tuple[1],
            manifest=peer_app_tuple[2],
        )
        rc8_proof.run_rc8_proof(
            evidence=evidence,
            root=root,
            main_bundle=main_bundle,
            peer_bundle=peer_bundle,
            long_gap_seconds=long_gap_seconds,
            post_gap_poll_seconds=post_gap_poll_seconds,
            include_case_d=(mode == "rc8_proof"),
        )
        _assert_real_launch_agents_unchanged(evidence, pre_install_real_launch_agents, real_launch_agents)
        if current_launchctl_labels() != pre_install_launchctl_labels:
            raise AttachAssertionError("launchctl_labels_changed")

    if deferred_matrix_error is not None:
        raise deferred_matrix_error


def main() -> int:
    if os.environ.get("GITHUB_ACTIONS") != "true" or "RUNNER_TEMP" not in os.environ:
        return 1
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    evidence = Evidence()
    exit_code = 0
    try:
        with TemporaryDirectory(prefix="foa-", dir=temp) as directory:
            run(evidence, Path(directory))
    except Exception as exc:
        # Exceptions, HTTP, subprocess and state can contain paths or PII.
        if not evidence.data.get("failure_reason"):
            evidence.data["failure_reason"] = f"unhandled_{type(exc).__name__}"
        exit_code = 1
    finally:
        case_d_md = evidence.data.pop("case_d_markdown", None)
        matrix_md = evidence.data.pop("matrix_markdown", None)
        mig_smoke_md = evidence.data.pop("migration_smoke_markdown", None)
        rc8_proof_md = evidence.data.pop("rc8_proof_markdown", None)
        text = json.dumps(evidence.data, indent=2) + "\n"
        (temp / RESULT_FILENAME).write_text(text, encoding="utf-8")
        summaries: list[str] = []
        diff_summary = evidence.data.get("diff_summary")
        if isinstance(diff_summary, dict) and "diff_classification" in diff_summary:
            summaries.append(render_diff_summary_markdown(evidence.data))
        if isinstance(matrix_md, str) and matrix_md:
            summaries.append(matrix_md)
        if isinstance(case_d_md, str) and case_d_md:
            summaries.append(case_d_md)
        if isinstance(mig_smoke_md, str) and mig_smoke_md:
            summaries.append(mig_smoke_md)
        if isinstance(rc8_proof_md, str) and rc8_proof_md:
            summaries.append(rc8_proof_md)
        if exit_code != 0:
            reason = str(evidence.data.get("failure_reason") or "unknown_failure")
            summaries.append(f"FAILURE_REASON={reason}\n")
        if summaries:
            combined = "\n".join(summaries)
            print(combined, end="")
            step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            if step_summary:
                with Path(step_summary).open("a", encoding="utf-8") as stream:
                    stream.write(combined)
        print(text, end="")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
