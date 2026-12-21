#!/usr/bin/env python3
"""Hosted cross-platform 3.2.14 script-home -> candidate `vibe upgrade` smoke harness.

Runs on macOS, Linux, and Windows hosted runners:
  1. Downloads and SHA-256 verifies the published v3.2.14 installer script
     (install.sh on macOS/Linux, install.ps1 on Windows), the published
     avibe_os 3.2.14 wheel, and the candidate wheel specified by
     CANDIDATE_WHEEL_URL (<url>#sha256=<64-hex>).
  2. Installs a real 3.2.14 script home into an isolated AVIBE_HOME under
     $RUNNER_TEMP (with a sibling sentinel second home left untouched).
  3. Seeds a minimal credential-free, hub-disabled V2Config on a free loopback
     port and starts the 3.2.14 service (`vibe start --no-open-browser`).
  4. Verifies `/ready`, `/health`, `/api/version` == `3.2.14`, and inserts a
     sentinel message row into `state/vibe.sqlite`.
  5. Runs `vibe upgrade` against the SHA-256-verified candidate wheel and waits
     for the restart supervisor to complete.
  6. Asserts:
     - old 3.2.14 service and UI PIDs stopped, with no leftover old processes
     - new candidate service and UI PIDs are running and listening
     - `/api/version` reports the candidate version
     - same home & SQLite database remain intact (message count & sentinel unchanged)
     - all CLI exit codes are 0
     - sibling sentinel second home is byte-for-byte untouched
  7. Writes strictly closed-field JSON evidence (PASS/FAIL verdict, booleans,
     integer counts/exit codes, and the closed platform enum) to EVIDENCE_PATH.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BASELINE_VERSION = "3.2.14"
BASELINE_WHEEL_URL = (
    "https://github.com/avibe-bot/avibe/releases/download/v3.2.14/avibe_os-3.2.14-py3-none-any.whl"
)
BASELINE_WHEEL_SHA256 = "60baa8f7961ed1895dee3c61d48244918662c8c653eec2af8142f91c45881718"
BASELINE_INSTALL_SH_URL = "https://raw.githubusercontent.com/avibe-bot/avibe/v3.2.14/install.sh"
BASELINE_INSTALL_SH_SHA256 = "60204934d6e4847e73badd065d8612b32367b2be2c7f921f7c0bbb146950698f"
BASELINE_INSTALL_PS1_URL = "https://raw.githubusercontent.com/avibe-bot/avibe/v3.2.14/install.ps1"
BASELINE_INSTALL_PS1_SHA256 = "0a17d128ae8158c17308d0a821f09e727ad8e1ce2f71f4bdb6e690487076d251"

DEFAULT_CANDIDATE_WHEEL_SPEC = (
    "https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc8/"
    "avibe_os-3.2.15rc8-py3-none-any.whl"
    "#sha256=9883812c5bd92c0544f61a3363a94feada5686e0581e9695c689a5c6107b4111"
)

CANDIDATE_WHEEL_URL_RE = re.compile(
    r"^https://github\.com/avibe-bot/avibe/releases/download/"
    r"(?P<tag>[A-Za-z0-9][A-Za-z0-9._-]*)/"
    r"(?P<filename>avibe_os-(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?)-py3-none-any\.whl)$"
)
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

# Named internal timeout budget (seconds). Sum must remain strictly below
# workflow timeout-minutes (35m = 2100s).
INSTALL_TIMEOUT_SECONDS = 300.0
START_TIMEOUT_SECONDS = 120.0
READY_TIMEOUT_SECONDS = 90.0
UPGRADE_TIMEOUT_SECONDS = 300.0
RESTART_TIMEOUT_SECONDS = 150.0
SETTLE_TIMEOUT_SECONDS = 45.0
LEFTOVER_TIMEOUT_SECONDS = 30.0
CANDIDATE_RESTART_CMD_TIMEOUT_SECONDS = 90.0
STOP_TIMEOUT_SECONDS = 90.0
CLEANUP_WAIT_SECONDS = 5.0

INTERNAL_TIMEOUT_BUDGET_SECONDS = (
    INSTALL_TIMEOUT_SECONDS
    + START_TIMEOUT_SECONDS
    + READY_TIMEOUT_SECONDS
    + UPGRADE_TIMEOUT_SECONDS
    + RESTART_TIMEOUT_SECONDS
    + SETTLE_TIMEOUT_SECONDS
    + LEFTOVER_TIMEOUT_SECONDS
    + CANDIDATE_RESTART_CMD_TIMEOUT_SECONDS
    + RESTART_TIMEOUT_SECONDS
    + SETTLE_TIMEOUT_SECONDS
    + LEFTOVER_TIMEOUT_SECONDS
    + STOP_TIMEOUT_SECONDS
    + LEFTOVER_TIMEOUT_SECONDS
    + STOP_TIMEOUT_SECONDS
    + CLEANUP_WAIT_SECONDS
)

ALLOWED_PLATFORMS = frozenset({"darwin", "linux", "win32"})
ALLOWED_VERDICTS = frozenset({"PASS", "FAIL"})
UPGRADE_INVOKED_BY_VALUE = "old-cli"
ALLOWED_RESTART_SUPERVISORS = frozenset({"candidate", "old", "unknown"})

BOOL_EVIDENCE_KEYS = frozenset(
    {
        "ok",
        "install_3_2_14_ok",
        "start_3_2_14_ready",
        "version_before_is_3_2_14",
        "db_seeded_ok",
        "restart_completed",
        "old_service_stopped",
        "no_leftover_old_process",
        "new_service_running",
        "new_version_matches_candidate",
        "new_service_version_matches_candidate",
        "candidate_cli_version_matches",
        "same_home_db_intact",
        "restart_from_candidate_ok",
        "stop_from_candidate_ok",
        "second_home_untouched",
        "cleanup_stopped",
    }
)

INT_EVIDENCE_KEYS = frozenset(
    {
        "schema_version",
        "install_3_2_14_rc",
        "start_3_2_14_rc",
        "db_message_count_before",
        "upgrade_rc",
        "db_message_count_after",
        "restart_from_candidate_rc",
        "stop_from_candidate_rc",
        "cleanup_signal_refused_count",
        "cleanup_unverified_live_count",
        "cleanup_verified_survivor_count",
    }
)

CLOSED_EVIDENCE_KEYS = (
    frozenset({"platform", "verdict", "upgrade_invoked_by", "upgrade_restart_supervisor"})
    | BOOL_EVIDENCE_KEYS
    | INT_EVIDENCE_KEYS
)

_SAFE_PASSTHROUGH_ENV_COMMON = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "USER",
    "LOGNAME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "UV_PYTHON_INSTALL_DIR",
    "UV_CACHE_DIR",
)

_SAFE_PASSTHROUGH_ENV_WIN32 = (
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "SYSTEMDRIVE",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PSMODULEPATH",
)

_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SENTINEL_MESSAGE_ID = "script-home-upgrade-smoke-sentinel-1"


@dataclass(frozen=True)
class HomeSnapshot:
    service_pid: int | None
    ui_pid: int | None
    service_create_time: float | None
    ui_create_time: float | None
    ready_ok: bool
    api_version: str | None
    service_lock_version: str | None = None


@dataclass(frozen=True)
class RecordedProcess:
    pid: int
    create_time: float | None
    cmdline: tuple[str, ...] | None
    avibe_home: Path
    verified: bool = True


def parse_candidate_wheel_spec(spec: str) -> tuple[str, str, str, str]:
    """Parse and strictly validate `<github-release-wheel-url>#sha256=<64-hex>`."""
    raw = spec.strip()
    if "#sha256=" not in raw:
        raise ValueError("candidate wheel spec must have the form <url>#sha256=<64-hex>")
    url, digest = raw.split("#sha256=", 1)
    url = url.strip()
    digest = digest.strip().lower()
    match = CANDIDATE_WHEEL_URL_RE.fullmatch(url)
    if not match:
        raise ValueError(f"unsupported candidate wheel URL: {url!r}")
    tag = match.group("tag")
    if ".." in tag:
        raise ValueError(f"invalid release tag segment in candidate wheel URL: {tag!r}")
    if not SHA256_HEX_RE.fullmatch(digest):
        raise ValueError("candidate wheel sha256 must be 64 lowercase hex characters")
    filename = match.group("filename")
    expected_version = match.group("version")
    return url, digest, filename, expected_version


def download_verified(
    url: str,
    dest: Path,
    expected_sha256: str,
    *,
    max_bytes: int = 200 * 1024 * 1024,
) -> Path:
    """Download a URL and fail closed unless its SHA-256 matches expected_sha256."""
    expected = expected_sha256.strip().lower()
    if not SHA256_HEX_RE.fullmatch(expected):
        raise ValueError("expected_sha256 must be 64 lowercase hex characters")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".download")
    hasher = hashlib.sha256()
    total = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "avibe-script-home-upgrade-smoke"})
        with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
            if resp.status != 200:
                raise ValueError(f"download {url} returned HTTP {resp.status}")
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"download {url} exceeded max size {max_bytes}")
                hasher.update(chunk)
                out.write(chunk)
        actual = hasher.hexdigest()
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch for {dest.name}: expected {expected}, got {actual}")
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def validate_closed_evidence(evidence: dict[str, object]) -> None:
    """Fail closed unless evidence contains only the closed schema of bools, ints, platform, and verdict."""
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be a dict")
    keys = set(evidence)
    if keys != CLOSED_EVIDENCE_KEYS:
        missing = sorted(CLOSED_EVIDENCE_KEYS - keys)
        extra = sorted(keys - CLOSED_EVIDENCE_KEYS)
        raise ValueError(f"closed evidence key mismatch: missing={missing} extra={extra}")
    if evidence["platform"] not in ALLOWED_PLATFORMS:
        raise ValueError(f"unsupported platform value: {evidence['platform']!r}")
    if evidence["verdict"] not in ALLOWED_VERDICTS:
        raise ValueError(f"unsupported verdict value: {evidence['verdict']!r}")
    if evidence["upgrade_invoked_by"] != UPGRADE_INVOKED_BY_VALUE:
        raise ValueError(
            f"unsupported upgrade_invoked_by value: {evidence['upgrade_invoked_by']!r}"
        )
    if evidence["upgrade_restart_supervisor"] not in ALLOWED_RESTART_SUPERVISORS:
        raise ValueError(
            f"unsupported upgrade_restart_supervisor value: {evidence['upgrade_restart_supervisor']!r}"
        )
    for key in BOOL_EVIDENCE_KEYS:
        if type(evidence[key]) is not bool:
            raise ValueError(f"evidence[{key!r}] must be bool, got {type(evidence[key]).__name__}")
    for key in INT_EVIDENCE_KEYS:
        if type(evidence[key]) is not int:
            raise ValueError(f"evidence[{key!r}] must be int, got {type(evidence[key]).__name__}")


def evaluate_evidence(checks: dict[str, object], *, platform_name: str) -> dict[str, object]:
    """Compute the closed-field PASS/FAIL verdict from raw observations."""
    install_rc = int(checks.get("install_3_2_14_rc", -1))
    install_ok = bool(checks.get("install_3_2_14_ok", False))
    start_rc = int(checks.get("start_3_2_14_rc", -1))
    start_ready = bool(checks.get("start_3_2_14_ready", False))
    version_before_ok = bool(checks.get("version_before_is_3_2_14", False))
    db_seeded_ok = bool(checks.get("db_seeded_ok", False))
    db_before = int(checks.get("db_message_count_before", -1))
    upgrade_rc = int(checks.get("upgrade_rc", -1))
    restart_completed = bool(checks.get("restart_completed", False))
    old_service_stopped = bool(checks.get("old_service_stopped", False))
    no_leftover_old = bool(checks.get("no_leftover_old_process", False))
    new_service_running = bool(checks.get("new_service_running", False))
    new_version_ok = bool(checks.get("new_version_matches_candidate", False))
    new_service_version_ok = bool(checks.get("new_service_version_matches_candidate", False))
    candidate_cli_version_ok = bool(checks.get("candidate_cli_version_matches", False))
    upgrade_restart_supervisor = str(checks.get("upgrade_restart_supervisor", "unknown"))
    if upgrade_restart_supervisor not in ALLOWED_RESTART_SUPERVISORS:
        upgrade_restart_supervisor = "unknown"
    same_home_db_intact = bool(checks.get("same_home_db_intact", False))
    db_after = int(checks.get("db_message_count_after", -1))
    restart_from_candidate_rc = int(checks.get("restart_from_candidate_rc", -1))
    restart_from_candidate_ok = bool(checks.get("restart_from_candidate_ok", False))
    stop_from_candidate_rc = int(checks.get("stop_from_candidate_rc", -1))
    stop_from_candidate_ok = bool(checks.get("stop_from_candidate_ok", False))
    second_home_untouched = bool(checks.get("second_home_untouched", False))
    cleanup_stopped = bool(checks.get("cleanup_stopped", False))
    refused_count = int(checks.get("cleanup_signal_refused_count", 0))
    unverified_count = int(checks.get("cleanup_unverified_live_count", 0))
    verified_survivor_count = int(checks.get("cleanup_verified_survivor_count", 0))

    ok = (
        install_rc == 0
        and install_ok
        and start_rc == 0
        and start_ready
        and version_before_ok
        and db_seeded_ok
        and db_before >= 1
        and upgrade_rc == 0
        and restart_completed
        and upgrade_restart_supervisor == "candidate"
        and old_service_stopped
        and no_leftover_old
        and new_service_running
        and new_version_ok
        and new_service_version_ok
        and candidate_cli_version_ok
        and same_home_db_intact
        and db_after == db_before
        and restart_from_candidate_rc == 0
        and restart_from_candidate_ok
        and stop_from_candidate_rc == 0
        and stop_from_candidate_ok
        and second_home_untouched
        and cleanup_stopped
        and unverified_count == 0
        and verified_survivor_count == 0
    )

    evidence: dict[str, object] = {
        "schema_version": 1,
        "platform": platform_name,
        "verdict": "PASS" if ok else "FAIL",
        "upgrade_invoked_by": UPGRADE_INVOKED_BY_VALUE,
        "upgrade_restart_supervisor": upgrade_restart_supervisor,
        "ok": ok,
        "install_3_2_14_rc": install_rc,
        "install_3_2_14_ok": install_ok,
        "start_3_2_14_rc": start_rc,
        "start_3_2_14_ready": start_ready,
        "version_before_is_3_2_14": version_before_ok,
        "db_seeded_ok": db_seeded_ok,
        "db_message_count_before": db_before,
        "upgrade_rc": upgrade_rc,
        "restart_completed": restart_completed,
        "old_service_stopped": old_service_stopped,
        "no_leftover_old_process": no_leftover_old,
        "new_service_running": new_service_running,
        "new_version_matches_candidate": new_version_ok,
        "new_service_version_matches_candidate": new_service_version_ok,
        "candidate_cli_version_matches": candidate_cli_version_ok,
        "same_home_db_intact": same_home_db_intact,
        "db_message_count_after": db_after,
        "restart_from_candidate_rc": restart_from_candidate_rc,
        "restart_from_candidate_ok": restart_from_candidate_ok,
        "stop_from_candidate_rc": stop_from_candidate_rc,
        "stop_from_candidate_ok": stop_from_candidate_ok,
        "second_home_untouched": second_home_untouched,
        "cleanup_stopped": cleanup_stopped,
        "cleanup_signal_refused_count": refused_count,
        "cleanup_unverified_live_count": unverified_count,
        "cleanup_verified_survivor_count": verified_survivor_count,
    }
    validate_closed_evidence(evidence)
    return evidence


def allocate_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_isolated_env(
    *,
    avibe_home: Path,
    iso_profile: Path,
    bin_dir: Path,
    tmp_dir: Path,
    platform_name: str | None = None,
) -> dict[str, str]:
    """Build a sanitized environment targeting only avibe_home under iso_profile."""
    plat = platform_name or sys.platform
    env: dict[str, str] = {}
    passthrough = list(_SAFE_PASSTHROUGH_ENV_COMMON)
    if plat == "win32":
        passthrough.extend(_SAFE_PASSTHROUGH_ENV_WIN32)
    for key in passthrough:
        value = os.environ.get(key)
        if value:
            env[key] = value

    sep = ";" if plat == "win32" else ":"
    existing_path = env.get("PATH", "")
    env["PATH"] = f"{bin_dir}{sep}{existing_path}" if existing_path else str(bin_dir)

    env.update(
        {
            "AVIBE_HOME": str(avibe_home),
            "UV_TOOL_BIN_DIR": str(bin_dir),
            "UV_TOOL_DIR": str(iso_profile / "uv-tools"),
            "TMPDIR": str(tmp_dir),
            "TEMP": str(tmp_dir),
            "TMP": str(tmp_dir),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
            "VIBE_ASKILL_AUTO_UPDATE": "0",
            "VIBE_INSTALL_SKIP_ASKILL": "1",
            "VIBE_INSTALL_SKIP_NODE": "1",
            "VIBE_INSTALL_SKIP_SHOW_RUNTIME": "1",
            "VIBE_INSTALL_SKIP_TMUX": "1",
            "VIBE_INSTALL_SKIP_AVAULT": "1",
            "VIBE_SHOW_RUNTIME_OFFLINE": "1",
            "VIBE_MODEL_HUB_ENGINE_OFFLINE": "1",
            "VIBE_TMUX_OFFLINE": "1",
            "VIBE_GIT_OFFLINE": "1",
        }
    )

    if plat == "win32":
        drive, tail = os.path.splitdrive(str(iso_profile))
        env.update(
            {
                "USERPROFILE": str(iso_profile),
                "HOMEDRIVE": drive or "C:",
                "HOMEPATH": tail or "\\",
                "APPDATA": str(iso_profile / "AppData" / "Roaming"),
                "LOCALAPPDATA": str(iso_profile / "AppData" / "Local"),
            }
        )
    else:
        env.update(
            {
                "HOME": str(iso_profile),
                "XDG_CONFIG_HOME": str(iso_profile / ".config"),
                "XDG_DATA_HOME": str(iso_profile / ".local" / "share"),
                "XDG_CACHE_HOME": str(iso_profile / ".cache"),
                "XDG_STATE_HOME": str(iso_profile / ".local" / "state"),
            }
        )
    return env


def _write_config_in_isolated_process(*, port: int) -> None:
    from config.v2_config import V2Config

    avibe_home = os.environ.get("AVIBE_HOME")
    if not avibe_home:
        raise RuntimeError("AVIBE_HOME must be set before seeding config")
    cfg = V2Config.default()
    cfg.ui.setup_host = "127.0.0.1"
    cfg.ui.setup_port = port
    cfg.ui.open_browser = False
    cfg.model_hub.enabled = False
    cfg.model_hub.runtime_default_applied = True
    cfg.update.auto_update = False
    cfg.update.check_interval_minutes = 0
    cfg.update.model_hub_engine_auto_update = False
    cfg.save(Path(avibe_home) / "config" / "config.json")


def seed_home_config(
    avibe_home: Path,
    *,
    port: int,
    iso_profile: Path,
    bin_dir: Path,
    tmp_dir: Path,
) -> None:
    env = build_isolated_env(
        avibe_home=avibe_home,
        iso_profile=iso_profile,
        bin_dir=bin_dir,
        tmp_dir=tmp_dir,
    )
    env["PYTHONPATH"] = str(REPO_ROOT)
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--seed-config-port", str(port)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"seed_home_config failed ({result.returncode}): {result.stderr.strip()}")


def read_pid_file(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        pid = int(raw.splitlines()[0].strip())
    except ValueError:
        return None
    return pid if pid > 0 else None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, OSError):
        return False


def pid_create_time(pid: int) -> float | None:
    if pid <= 0:
        return None
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return float(proc.create_time())
    except (psutil.Error, OSError):
        return None


def http_get_json(port: int, path: str, *, timeout: float = 3.0) -> dict | None:
    url = f"http://127.0.0.1:{port}{path}"
    try:
        with _HTTP_OPENER.open(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8"))
            return payload if isinstance(payload, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def probe_http_ready_and_version(port: int) -> tuple[bool, str | None]:
    ready = http_get_json(port, "/ready")
    health = http_get_json(port, "/health")
    version_doc = http_get_json(port, "/api/version")
    ready_ok = (
        isinstance(ready, dict)
        and ready.get("ready") is True
        and isinstance(health, dict)
        and health.get("status") == "ok"
    )
    current_version = (
        version_doc.get("current")
        if isinstance(version_doc, dict) and isinstance(version_doc.get("current"), str)
        else None
    )
    return ready_ok, current_version


def read_service_lock_version(avibe_home: Path, *, expected_pid: int | None) -> str | None:
    """Read the running service's own avibe_version from runtime/service.lock."""
    if expected_pid is None or expected_pid <= 0:
        return None
    lock_path = avibe_home / "runtime" / "service.lock"
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("pid") != expected_pid or payload.get("phase") != "running":
        return None
    version = payload.get("avibe_version")
    return version if isinstance(version, str) and version else None


def snapshot_home(avibe_home: Path, *, port: int) -> HomeSnapshot:
    svc_pid = read_pid_file(avibe_home / "runtime" / "vibe.pid")
    ui_pid = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
    ready_ok, api_version = probe_http_ready_and_version(port)
    return HomeSnapshot(
        service_pid=svc_pid,
        ui_pid=ui_pid,
        service_create_time=pid_create_time(svc_pid) if svc_pid else None,
        ui_create_time=pid_create_time(ui_pid) if ui_pid else None,
        ready_ok=ready_ok,
        api_version=api_version,
        service_lock_version=read_service_lock_version(avibe_home, expected_pid=svc_pid),
    )


def wait_for_home_ready(
    avibe_home: Path,
    *,
    port: int,
    expected_version: str | None = None,
    timeout: float = READY_TIMEOUT_SECONDS,
) -> HomeSnapshot:
    deadline = time.monotonic() + timeout
    last = snapshot_home(avibe_home, port=port)
    while time.monotonic() < deadline:
        last = snapshot_home(avibe_home, port=port)
        version_ok = expected_version is None or (
            last.api_version == expected_version and last.service_lock_version == expected_version
        )
        if (
            last.service_pid is not None
            and last.ui_pid is not None
            and last.service_create_time is not None
            and last.ui_create_time is not None
            and last.ready_ok
            and version_ok
        ):
            return last
        time.sleep(0.5)
    raise RuntimeError(
        f"home {avibe_home.name} did not become ready within {timeout:.0f}s: "
        f"svc={last.service_pid} ui={last.ui_pid} ready={last.ready_ok} "
        f"ui_ver={last.api_version} svc_ver={last.service_lock_version}"
    )


_INSTALL_GEN_RE = re.compile(r"install-generations[/\\]([A-Za-z0-9._-]+)")


def extract_install_generation_id(text: str | None) -> str | None:
    """Extract the install-generations/<gen-id> segment from a path or command line."""
    if not text:
        return None
    match = _INSTALL_GEN_RE.search(text)
    return match.group(1) if match else None


def process_install_generation(pid: int | None) -> str | None:
    """Return the install-generations/<gen-id> running inside pid (or its venv launcher parent)."""
    if pid is None or pid <= 0:
        return None
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        candidates: list[str] = list(proc.cmdline())
        try:
            env = proc.environ()
            for key in ("VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
                val = env.get(key)
                if val:
                    candidates.append(val)
        except (psutil.Error, OSError):
            pass
        try:
            parent = proc.parent()
            if parent is not None:
                candidates.extend(parent.cmdline())
        except (psutil.Error, OSError):
            pass
    except (psutil.Error, OSError):
        return None
    for item in candidates:
        gen = extract_install_generation_id(item)
        if gen:
            return gen
    return None


def classify_restart_supervisor(
    supervisor_gen: str | None,
    *,
    old_service_gen: str | None,
    new_service_gen: str | None,
) -> str:
    """Classify the observed restart supervisor generation as 'candidate', 'old', or 'unknown'."""
    if not supervisor_gen or not old_service_gen or not new_service_gen:
        return "unknown"
    if old_service_gen == new_service_gen:
        return "unknown"
    if supervisor_gen == new_service_gen:
        return "candidate"
    if supervisor_gen == old_service_gen:
        return "old"
    return "unknown"


class _SupervisorObserver:
    """Background poller that observes restart_status supervisor_pid generation during upgrade."""

    def __init__(self, status_path: Path, *, previous_job_id: str | None = None) -> None:
        self._status_path = status_path
        self._previous_job_id = previous_job_id
        self._stop = threading.Event()
        self.observed_gen: str | None = None
        self._thread = threading.Thread(target=self._run, name="supervisor-observer", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop.is_set() and self.observed_gen is None:
            try:
                payload = json.loads(self._status_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = None
            if isinstance(payload, dict):
                job_id = payload.get("job_id")
                sup_pid = payload.get("supervisor_pid")
                if (
                    isinstance(job_id, str)
                    and job_id
                    and job_id != self._previous_job_id
                    and isinstance(sup_pid, int)
                    and sup_pid > 0
                ):
                    gen = process_install_generation(sup_pid)
                    if gen:
                        self.observed_gen = gen
                        return
            self._stop.wait(0.05)


def wait_for_restart_complete(
    avibe_home: Path,
    *,
    port: int,
    old_service_pid: int,
    old_ui_pid: int,
    expected_version: str,
    previous_job_id: str | None = None,
    timeout: float = RESTART_TIMEOUT_SECONDS,
    settle_timeout: float = SETTLE_TIMEOUT_SECONDS,
) -> tuple[bool, HomeSnapshot, str | None, str | None]:
    """Wait for a new restart job (distinct from previous_job_id) to succeed and settle.

    Returns ``(ok, snap, job_id, observed_supervisor_gen)``.
    """
    status_path = avibe_home / "runtime" / "restart_status.json"
    deadline = time.monotonic() + timeout
    succeeded = False
    observed_job_id: str | None = None
    observed_supervisor_gen: str | None = None
    while time.monotonic() < deadline:
        try:
            payload = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict):
            job_id = payload.get("job_id")
            if isinstance(job_id, str) and job_id and job_id != previous_job_id:
                observed_job_id = job_id
                if observed_supervisor_gen is None:
                    sup_pid = payload.get("supervisor_pid")
                    if isinstance(sup_pid, int) and sup_pid > 0:
                        observed_supervisor_gen = process_install_generation(sup_pid)
                state = payload.get("state")
                if state == "succeeded" and payload.get("ok") is True:
                    succeeded = True
                    break
                if state in {"failed", "rolled_back"}:
                    succeeded = False
                    break
        time.sleep(0.1 if observed_supervisor_gen is None else 0.5)
    if not succeeded:
        return False, snapshot_home(avibe_home, port=port), observed_job_id, observed_supervisor_gen

    settle_deadline = time.monotonic() + settle_timeout
    while True:
        snap = snapshot_home(avibe_home, port=port)
        if (
            snap.service_pid not in (None, old_service_pid)
            and snap.ui_pid not in (None, old_ui_pid)
            and snap.service_create_time is not None
            and snap.ui_create_time is not None
            and snap.ready_ok
            and snap.api_version == expected_version
            and snap.service_lock_version == expected_version
            and not pid_alive(old_service_pid)
            and not pid_alive(old_ui_pid)
        ):
            return True, snap, observed_job_id, observed_supervisor_gen
        if time.monotonic() >= settle_deadline:
            return False, snap, observed_job_id, observed_supervisor_gen
        time.sleep(0.5)


def seed_sentinel_message(avibe_home: Path) -> int:
    """Insert a deterministic sentinel message into state/vibe.sqlite and return total count."""
    db_path = avibe_home / "state" / "vibe.sqlite"
    if not db_path.is_file():
        raise RuntimeError(f"SQLite database missing at {db_path}")
    now_iso = "2026-12-21T00:00:00Z"
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        conn.execute(
            """
            INSERT INTO messages (
                id, platform, author, type, content_text, content_json,
                metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _SENTINEL_MESSAGE_ID,
                "avibe",
                "user",
                "user",
                "script home upgrade smoke sentinel",
                json.dumps({"text": "script home upgrade smoke sentinel"}),
                "{}",
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def read_message_count_and_sentinel(avibe_home: Path) -> tuple[int, bool]:
    db_path = avibe_home / "state" / "vibe.sqlite"
    if not db_path.is_file():
        return -1, False
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=15.0)
    try:
        count_row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        sentinel_row = conn.execute(
            "SELECT 1 FROM messages WHERE id = ?",
            (_SENTINEL_MESSAGE_ID,),
        ).fetchone()
        return (int(count_row[0]) if count_row else 0), (sentinel_row is not None)
    finally:
        conn.close()


def snapshot_tree(root: Path) -> dict[str, tuple[str, str]]:
    """Capture a deterministic snapshot of every file, dir, and symlink under root."""
    entries: dict[str, tuple[str, str]] = {}
    if not root.exists():
        return entries
    for current, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        base = Path(current)
        for name in dirs:
            path = base / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                entries[rel] = ("symlink", os.readlink(path))
            else:
                entries[rel] = ("dir", "")
        for name in files:
            path = base / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                entries[rel] = ("symlink", os.readlink(path))
            else:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                entries[rel] = ("file", digest)
    return entries


def find_home_live_pids(avibe_home: Path) -> set[int]:
    """Return PIDs of live processes whose AVIBE_HOME matches avibe_home."""
    target = avibe_home.resolve()
    found: set[int] = set()
    for proc in psutil.process_iter(attrs=["pid"]):
        pid = proc.info.get("pid")
        if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
            continue
        try:
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                continue
            env_home = proc.environ().get("AVIBE_HOME")
            if env_home and Path(env_home).resolve() == target:
                found.add(pid)
        except (psutil.Error, OSError):
            continue
    return found


def snapshot_home_live_identities(avibe_home: Path, *, extra_pids: Iterable[int] = ()) -> dict[int, float]:
    """Return {pid: create_time} for every live process currently belonging to avibe_home."""
    pids = find_home_live_pids(avibe_home) | {pid for pid in extra_pids if pid > 0}
    identities: dict[int, float] = {}
    for pid in pids:
        ctime = pid_create_time(pid)
        if ctime is not None:
            identities[pid] = ctime
    return identities


def wait_for_no_leftover_old_processes(
    *,
    old_identities: dict[int, float],
    timeout: float = LEFTOVER_TIMEOUT_SECONDS,
) -> bool:
    """Wait up to timeout until every pre-upgrade/pre-restart process identity has exited.

    Distinguishes recycled PIDs via create_time so a freshly spawned process
    reusing an old PID is not mistaken for a leftover old process.
    """
    deadline = time.monotonic() + timeout
    while True:
        still_old = [
            pid
            for pid, old_ctime in old_identities.items()
            if (cur_ctime := pid_create_time(pid)) is not None and abs(cur_ctime - old_ctime) <= 0.01
        ]
        if not still_old:
            return True
        if time.monotonic() >= deadline:
            print(f"LEFTOVER_OLD_PIDS count={len(still_old)}", flush=True)
            return False
        time.sleep(0.5)


def wait_for_home_fully_stopped(
    avibe_home: Path,
    *,
    old_identities: dict[int, float],
    timeout: float = LEFTOVER_TIMEOUT_SECONDS,
) -> bool:
    """Wait up to timeout until every process carrying avibe_home has exited."""
    deadline = time.monotonic() + timeout
    while True:
        old_gone = all(
            (cur_ctime := pid_create_time(pid)) is None or abs(cur_ctime - old_ctime) > 0.01
            for pid, old_ctime in old_identities.items()
        )
        live_home_pids = find_home_live_pids(avibe_home)
        if old_gone and not live_home_pids:
            return True
        if time.monotonic() >= deadline:
            print(f"LEFTOVER_STOP_PIDS count={len(live_home_pids)} old_gone={old_gone}", flush=True)
            return False
        time.sleep(0.5)


def record_live_process(pid: int | None, *, avibe_home: Path) -> RecordedProcess | None:
    """Capture birth identity (PID, create_time, cmdline, AVIBE_HOME) for safe cleanup.

    Returns None only when the PID is absent or already exited. If live but
    identity/AVIBE_HOME cannot be verified (e.g. AccessDenied), returns an
    unverified RecordedProcess so cleanup never signals it and fails closed if
    it is still alive at the end.
    """
    if pid is None or pid <= 0 or not pid_alive(pid):
        return None
    resolved_target = avibe_home.resolve()
    ctime = pid_create_time(pid)
    try:
        proc = psutil.Process(pid)
        cmdline = tuple(proc.cmdline())
        env_home = proc.environ().get("AVIBE_HOME")
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError):
        if not pid_alive(pid):
            return None
        return RecordedProcess(pid=pid, create_time=ctime, cmdline=None, avibe_home=resolved_target, verified=False)
    if ctime is None or not cmdline or not env_home:
        if not pid_alive(pid):
            return None
        return RecordedProcess(pid=pid, create_time=ctime, cmdline=None, avibe_home=resolved_target, verified=False)
    try:
        if Path(env_home).resolve() != resolved_target:
            if not pid_alive(pid):
                return None
            return RecordedProcess(pid=pid, create_time=ctime, cmdline=None, avibe_home=resolved_target, verified=False)
    except OSError:
        if not pid_alive(pid):
            return None
        return RecordedProcess(pid=pid, create_time=ctime, cmdline=None, avibe_home=resolved_target, verified=False)
    return RecordedProcess(pid=pid, create_time=ctime, cmdline=cmdline, avibe_home=resolved_target, verified=True)


def record_home_processes(
    snap: HomeSnapshot,
    *,
    avibe_home: Path,
    recorded: list[RecordedProcess],
) -> None:
    seen = {(item.pid, item.create_time, item.avibe_home, item.verified) for item in recorded}
    for pid in (snap.service_pid, snap.ui_pid):
        entry = record_live_process(pid, avibe_home=avibe_home)
        if entry is not None:
            key = (entry.pid, entry.create_time, entry.avibe_home, entry.verified)
            if key not in seen:
                recorded.append(entry)
                seen.add(key)


def _verified_live_process(recorded: RecordedProcess) -> psutil.Process | None:
    """Return a single live psutil.Process verified against birth identity, or None."""
    if not recorded.verified or recorded.pid <= 0 or recorded.create_time is None or not recorded.cmdline:
        return None
    try:
        proc = psutil.Process(recorded.pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        if abs(float(proc.create_time()) - recorded.create_time) > 0.01:
            return None
        cmdline = tuple(proc.cmdline())
        env_home = proc.environ().get("AVIBE_HOME")
    except (psutil.Error, OSError):
        return None
    if not cmdline or cmdline != recorded.cmdline or not env_home:
        return None
    try:
        if Path(env_home).resolve() != recorded.avibe_home.resolve():
            return None
    except OSError:
        return None
    return proc


def process_matches_recorded_identity(recorded: RecordedProcess) -> bool:
    """Fail closed unless the live PID still matches create_time, cmdline, and temp AVIBE_HOME."""
    return _verified_live_process(recorded) is not None


def terminate_recorded_pids(
    recorded: Iterable[RecordedProcess],
    *,
    terminate_wait_seconds: float = CLEANUP_WAIT_SECONDS,
) -> tuple[int, int, int]:
    """Signal only live processes proven on one psutil.Process handle to match their recorded identity.

    Returns ``(refused_count, unverified_live_count, verified_survivor_count)``.
    """
    refused_count = 0
    unverified_live_count = 0
    pending: list[RecordedProcess] = []
    seen: set[tuple[int, float | None, Path, bool]] = set()
    seen_unverified_pids: set[int] = set()

    for rec in recorded:
        key = (rec.pid, rec.create_time, rec.avibe_home, rec.verified)
        if key in seen or rec.pid <= 0:
            continue
        seen.add(key)
        if not pid_alive(rec.pid):
            continue
        if not rec.verified:
            if rec.pid not in seen_unverified_pids:
                seen_unverified_pids.add(rec.pid)
                unverified_live_count += 1
            continue
        proc = _verified_live_process(rec)
        if proc is None:
            if pid_alive(rec.pid):
                refused_count += 1
            continue
        try:
            proc.terminate()
            pending.append(rec)
        except (psutil.Error, OSError):
            pending.append(rec)

    deadline = time.monotonic() + terminate_wait_seconds
    while pending and time.monotonic() < deadline:
        pending = [rec for rec in pending if pid_alive(rec.pid)]
        if pending:
            time.sleep(0.2)

    verified_survivor_count = 0
    for rec in pending:
        if not pid_alive(rec.pid):
            continue
        proc = _verified_live_process(rec)
        if proc is None:
            if pid_alive(rec.pid):
                refused_count += 1
            continue
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except (psutil.Error, OSError):
            pass
        if _verified_live_process(rec) is not None:
            verified_survivor_count += 1
    return refused_count, unverified_live_count, verified_survivor_count


def write_evidence_atomic(path: Path, evidence: dict[str, object]) -> None:
    validate_closed_evidence(evidence)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _install_v3_2_14_script_home(
    *,
    downloads: Path,
    work_root: Path,
    env: dict[str, str],
    baseline_wheel: Path,
) -> subprocess.CompletedProcess[str]:
    install_env = {**env, "AVIBE_INSTALL_PACKAGE_SPEC": str(baseline_wheel)}
    if sys.platform == "win32":
        installer = download_verified(
            BASELINE_INSTALL_PS1_URL,
            downloads / "install.ps1",
            BASELINE_INSTALL_PS1_SHA256,
        )
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            raise RuntimeError("pwsh or powershell is required on Windows")
        cmd = [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(installer)]
    else:
        installer = download_verified(
            BASELINE_INSTALL_SH_URL,
            downloads / "install.sh",
            BASELINE_INSTALL_SH_SHA256,
        )
        cmd = ["/bin/bash", str(installer)]
    return subprocess.run(
        cmd,
        cwd=str(work_root),
        env=install_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=INSTALL_TIMEOUT_SECONDS,
        check=False,
    )


def run_smoke(work_root: Path, evidence_path: Path, *, candidate_wheel_spec: str) -> dict[str, object]:
    platform_name = sys.platform
    if platform_name not in ALLOWED_PLATFORMS:
        raise RuntimeError(f"unsupported platform for this smoke harness: {platform_name}")

    candidate_url, candidate_sha256, candidate_filename, expected_version = parse_candidate_wheel_spec(
        candidate_wheel_spec
    )

    downloads = work_root / "downloads"
    iso_profile = work_root / "isolated-profile"
    bin_dir = iso_profile / ".local" / "bin"
    tmp_dir = work_root / "tmp"
    home_primary = work_root / "home-primary"
    home_sentinel = work_root / "home-sentinel"
    for directory in (
        downloads,
        iso_profile,
        bin_dir,
        tmp_dir,
        home_primary,
        home_sentinel / "config",
        home_sentinel / "state",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    if platform_name == "win32":
        (iso_profile / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
        (iso_profile / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)

    (home_sentinel / "config" / "config.json").write_text('{"sentinel": true}\n', encoding="utf-8")
    (home_sentinel / "state" / "sentinel.txt").write_text("untouched-second-home\n", encoding="utf-8")
    sentinel_before = snapshot_tree(home_sentinel)

    vibe_bin = bin_dir / ("vibe.exe" if platform_name == "win32" else "vibe")
    service_env = build_isolated_env(
        avibe_home=home_primary,
        iso_profile=iso_profile,
        bin_dir=bin_dir,
        tmp_dir=tmp_dir,
        platform_name=platform_name,
    )

    checks: dict[str, object] = {}
    recorded_processes: list[RecordedProcess] = []
    port: int | None = None

    try:
        baseline_wheel = download_verified(
            BASELINE_WHEEL_URL,
            downloads / "avibe_os-3.2.14-py3-none-any.whl",
            BASELINE_WHEEL_SHA256,
        )
        candidate_wheel = download_verified(
            candidate_url,
            downloads / candidate_filename,
            candidate_sha256,
        )

        # 1. Install published 3.2.14 script home.
        install_res = _install_v3_2_14_script_home(
            downloads=downloads,
            work_root=work_root,
            env=service_env,
            baseline_wheel=baseline_wheel,
        )
        checks["install_3_2_14_rc"] = install_res.returncode
        checks["install_3_2_14_ok"] = install_res.returncode == 0 and vibe_bin.is_file()
        if not checks["install_3_2_14_ok"]:
            raise RuntimeError(f"3.2.14 install failed (rc={install_res.returncode}): {install_res.stderr[-500:]}")
        print(f"INSTALL 3.2.14 ok: bin={vibe_bin.name}", flush=True)

        # 2. Seed config on a dedicated free port and start 3.2.14.
        port = allocate_free_port()
        seed_home_config(
            home_primary,
            port=port,
            iso_profile=iso_profile,
            bin_dir=bin_dir,
            tmp_dir=tmp_dir,
        )
        start_res = subprocess.run(
            [str(vibe_bin), "start", "--no-open-browser"],
            cwd=str(work_root),
            env=service_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=START_TIMEOUT_SECONDS,
            check=False,
        )
        checks["start_3_2_14_rc"] = start_res.returncode
        if start_res.returncode != 0:
            raise RuntimeError(f"3.2.14 start failed (rc={start_res.returncode}): {start_res.stderr[-500:]}")

        snap_before = wait_for_home_ready(home_primary, port=port, expected_version=BASELINE_VERSION)
        record_home_processes(snap_before, avibe_home=home_primary, recorded=recorded_processes)
        checks["start_3_2_14_ready"] = True
        checks["version_before_is_3_2_14"] = (
            snap_before.api_version == BASELINE_VERSION
            and snap_before.service_lock_version == BASELINE_VERSION
        )
        assert snap_before.service_pid is not None and snap_before.ui_pid is not None

        # 3. Seed sentinel message in SQLite to prove DB continuity.
        msg_count_before = seed_sentinel_message(home_primary)
        checks["db_message_count_before"] = msg_count_before
        checks["db_seeded_ok"] = msg_count_before >= 1
        print(
            f"START 3.2.14 ok: port={port} svc={snap_before.service_pid} ui={snap_before.ui_pid} "
            f"messages={msg_count_before}",
            flush=True,
        )

        # 4. Run `vibe upgrade` pointing to the verified candidate wheel.
        old_service_gen = process_install_generation(snap_before.service_pid)
        pre_upgrade_identities = snapshot_home_live_identities(
            home_primary,
            extra_pids=(snap_before.service_pid, snap_before.ui_pid),
        )
        advertised = work_root / "latest.json"
        advertised.write_text('{"info":{"version":"9999.0.0"}}\n', encoding="utf-8")
        upgrade_env = {
            **service_env,
            "AVIBE_UPDATE_METADATA_URL": advertised.as_uri(),
            "AVIBE_UPGRADE_PACKAGE_SPEC": str(candidate_wheel),
        }
        observer = _SupervisorObserver(home_primary / "runtime" / "restart_status.json")
        observer.start()
        try:
            upgrade_res = subprocess.run(
                [str(vibe_bin), "upgrade"],
                cwd=str(work_root),
                env=upgrade_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=UPGRADE_TIMEOUT_SECONDS,
                check=False,
            )
            checks["upgrade_rc"] = upgrade_res.returncode
            if upgrade_res.returncode != 0:
                raise RuntimeError(f"vibe upgrade failed (rc={upgrade_res.returncode}): {upgrade_res.stderr[-500:]}")

            restart_ok, snap_after, upgrade_job_id, polled_supervisor_gen = wait_for_restart_complete(
                home_primary,
                port=port,
                old_service_pid=snap_before.service_pid,
                old_ui_pid=snap_before.ui_pid,
                expected_version=expected_version,
            )
        finally:
            observer.stop()
        upgrade_supervisor_gen = observer.observed_gen or polled_supervisor_gen
        record_home_processes(snap_after, avibe_home=home_primary, recorded=recorded_processes)
        new_service_gen = process_install_generation(snap_after.service_pid)
        checks["upgrade_restart_supervisor"] = classify_restart_supervisor(
            upgrade_supervisor_gen,
            old_service_gen=old_service_gen,
            new_service_gen=new_service_gen,
        )

        checks["restart_completed"] = restart_ok
        checks["old_service_stopped"] = (
            not pid_alive(snap_before.service_pid) and not pid_alive(snap_before.ui_pid)
        )
        checks["no_leftover_old_process"] = (
            checks["old_service_stopped"]
            and wait_for_no_leftover_old_processes(old_identities=pre_upgrade_identities)
        )
        checks["new_service_running"] = (
            snap_after.service_pid not in (None, snap_before.service_pid)
            and snap_after.ui_pid not in (None, snap_before.ui_pid)
            and snap_after.service_create_time is not None
            and snap_after.ui_create_time is not None
            and snap_after.ready_ok
        )
        checks["new_version_matches_candidate"] = snap_after.api_version == expected_version
        checks["new_service_version_matches_candidate"] = (
            snap_after.service_lock_version == expected_version
        )

        msg_count_after, sentinel_after = read_message_count_and_sentinel(home_primary)
        checks["db_message_count_after"] = msg_count_after
        checks["same_home_db_intact"] = sentinel_after and msg_count_after == msg_count_before
        sentinel_untouched_after_upgrade = snapshot_tree(home_sentinel) == sentinel_before
        print(
            f"UPGRADE done: restart_ok={restart_ok} supervisor={checks['upgrade_restart_supervisor']} "
            f"new_svc={snap_after.service_pid} new_ui={snap_after.ui_pid} "
            f"ui_ver={snap_after.api_version} svc_ver={snap_after.service_lock_version} messages={msg_count_after}",
            flush=True,
        )

        # Verify the active launcher binary now reports the candidate version before step 5.
        cli_ver_res = subprocess.run(
            [str(vibe_bin), "version", "--json"],
            cwd=str(work_root),
            env=service_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        try:
            cli_ver_doc = json.loads(cli_ver_res.stdout) if cli_ver_res.returncode == 0 else None
        except ValueError:
            cli_ver_doc = None
        checks["candidate_cli_version_matches"] = (
            cli_ver_res.returncode == 0
            and isinstance(cli_ver_doc, dict)
            and cli_ver_doc.get("version") == expected_version
        )

        # 5. Run `vibe restart` FROM THE CANDIDATE CLI (second exercise of candidate restart/stop).
        assert snap_after.service_pid is not None and snap_after.ui_pid is not None
        pre_restart_identities = snapshot_home_live_identities(
            home_primary,
            extra_pids=(snap_after.service_pid, snap_after.ui_pid),
        )
        cand_restart_res = subprocess.run(
            [str(vibe_bin), "restart"],
            cwd=str(work_root),
            env=service_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CANDIDATE_RESTART_CMD_TIMEOUT_SECONDS,
            check=False,
        )
        checks["restart_from_candidate_rc"] = cand_restart_res.returncode
        cand_restart_ok, snap_restarted, _cand_job_id, _cand_sup = wait_for_restart_complete(
            home_primary,
            port=port,
            old_service_pid=snap_after.service_pid,
            old_ui_pid=snap_after.ui_pid,
            expected_version=expected_version,
            previous_job_id=upgrade_job_id,
        )
        record_home_processes(snap_restarted, avibe_home=home_primary, recorded=recorded_processes)
        no_pre_restart_leftover = wait_for_no_leftover_old_processes(
            old_identities=pre_restart_identities,
        )
        msg_count_after_restart, sentinel_after_restart = read_message_count_and_sentinel(home_primary)
        sentinel_untouched_after_restart = snapshot_tree(home_sentinel) == sentinel_before
        checks["restart_from_candidate_ok"] = (
            cand_restart_res.returncode == 0
            and cand_restart_ok
            and snap_restarted.service_pid not in (None, snap_after.service_pid)
            and snap_restarted.ui_pid not in (None, snap_after.ui_pid)
            and snap_restarted.service_create_time is not None
            and snap_restarted.ui_create_time is not None
            and snap_restarted.ready_ok
            and snap_restarted.api_version == expected_version
            and snap_restarted.service_lock_version == expected_version
            and no_pre_restart_leftover
            and sentinel_after_restart
            and msg_count_after_restart == msg_count_before
            and sentinel_untouched_after_restart
        )
        print(
            f"CANDIDATE_RESTART done: rc={cand_restart_res.returncode} ok={checks['restart_from_candidate_ok']} "
            f"svc={snap_restarted.service_pid} ui={snap_restarted.ui_pid}",
            flush=True,
        )

        # 6. Run `vibe stop` FROM THE CANDIDATE CLI and assert the home is cleanly down.
        pre_stop_identities = snapshot_home_live_identities(
            home_primary,
            extra_pids=tuple(p for p in (snap_restarted.service_pid, snap_restarted.ui_pid) if p is not None),
        )
        cand_stop_res = subprocess.run(
            [str(vibe_bin), "stop"],
            cwd=str(work_root),
            env=service_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=STOP_TIMEOUT_SECONDS,
            check=False,
        )
        checks["stop_from_candidate_rc"] = cand_stop_res.returncode
        all_down_after_stop = wait_for_home_fully_stopped(
            home_primary,
            old_identities=pre_stop_identities,
        )
        sentinel_untouched_after_stop = snapshot_tree(home_sentinel) == sentinel_before
        checks["stop_from_candidate_ok"] = (
            cand_stop_res.returncode == 0
            and all_down_after_stop
            and not (home_primary / "runtime" / "vibe.pid").exists()
            and not (home_primary / "runtime" / "vibe-ui.pid").exists()
            and sentinel_untouched_after_stop
        )
        checks["second_home_untouched"] = (
            sentinel_untouched_after_upgrade
            and sentinel_untouched_after_restart
            and sentinel_untouched_after_stop
        )
        print(
            f"CANDIDATE_STOP done: rc={cand_stop_res.returncode} ok={checks['stop_from_candidate_ok']}",
            flush=True,
        )
    finally:
        if vibe_bin.is_file():
            try:
                stop_res = subprocess.run(
                    [str(vibe_bin), "stop"],
                    cwd=str(work_root),
                    env=service_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=STOP_TIMEOUT_SECONDS,
                    check=False,
                )
                checks["cleanup_stopped"] = (
                    stop_res.returncode == 0 and not (home_primary / "runtime" / "vibe.pid").exists()
                )
            except (subprocess.TimeoutExpired, OSError):
                checks["cleanup_stopped"] = False
        else:
            checks["cleanup_stopped"] = True
        refused_count, unverified_count, verified_survivor_count = terminate_recorded_pids(recorded_processes)
        checks["cleanup_signal_refused_count"] = refused_count
        checks["cleanup_unverified_live_count"] = unverified_count
        checks["cleanup_verified_survivor_count"] = verified_survivor_count
        evidence = evaluate_evidence(checks, platform_name=platform_name)
        write_evidence_atomic(evidence_path, evidence)
        print(
            f"EVIDENCE_WRITTEN platform={evidence['platform']} verdict={evidence['verdict']} ok={evidence['ok']}",
            flush=True,
        )

    return evidence


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "--seed-config-port":
        _write_config_in_isolated_process(port=int(args[1]))
        return 0

    runner_temp = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()).resolve()
    evidence_env = os.environ.get("EVIDENCE_PATH")
    evidence_path = (
        Path(evidence_env).resolve()
        if evidence_env
        else runner_temp / f"script-home-upgrade-{sys.platform}.json"
    )
    candidate_spec = os.environ.get("CANDIDATE_WHEEL_URL") or DEFAULT_CANDIDATE_WHEEL_SPEC
    work_root = Path(tempfile.mkdtemp(prefix="avibe-script-upgrade-", dir=str(runner_temp)))
    try:
        evidence = run_smoke(work_root, evidence_path, candidate_wheel_spec=candidate_spec)
    except Exception as exc:
        print(f"SMOKE_FAILED: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
    return 0 if evidence.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
