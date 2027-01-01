"""Hosted macOS signed-Desktop standing gate: relaunches (`a`), self-update (`b`), and rollback (`c`).

Runs only on GitHub-hosted `macos-26` (`workflow_dispatch` from `master`) with
`permissions: contents: read` and zero secrets. DMG URLs are derived canonically
from `previous_tag` / `target_tag`; checksums come from each release's signed
`SHA256SUMS` + `.sig` verified against `desktop/updater/public-key.txt`.
"""
from __future__ import annotations

import argparse, json, os, platform, plistlib, re, shutil, sqlite3, subprocess, sys, threading, time
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import macos_ax_helper as ax_helper  # noqa: E402
from scripts import smoke_desktop_case_d as case_d  # noqa: E402
from scripts import smoke_desktop_first_open_attach as base  # noqa: E402
from scripts import smoke_desktop_rc8_proof as rc8  # noqa: E402
from scripts import smoke_published_intel_desktop as intel_smoke  # noqa: E402
from scripts.ipc_row import witness  # noqa: E402

PORT = base.PORT
UPDATE_STATUS_REL = case_d.APP_SUPPORT_REL / "update-status.json"
UPDATE_CHANNEL_REL = case_d.APP_SUPPORT_REL / "update-channel.json"
UPDATE_ROLLBACK_REL = case_d.APP_SUPPORT_REL / "update-rollback.json"
UPDATE_SKIPPED_REL = case_d.APP_SUPPORT_REL / "update-skipped.json"
BOOTSTRAP_LOG_REL = case_d.APP_SUPPORT_REL / "bootstrap.log"
ROLLBACK_REFUSED_OCCUPIED_WAIT_SECONDS = 480.0
RUNTIME_TREES_REL = case_d.APP_SUPPORT_REL / "runtime" / "trees.noindex"
ROLLBACK_BACKUP_NAME = ".avibe-rollback-previous.app"
# Keep False for the standing gate so every rollback row runs; only temporary
# diagnostic branches may narrow to way-back rows alone.
ROLLBACK_DIAGNOSTIC_ONLY_WAY_BACK = False
POST_ROLLED_BACK_HANG_SECONDS = 90.0
HARD_CASE_OBSERVE_SECONDS = 5.0
HELD_PROCESS_MAX_CPUTIME_SECONDS = 0.05
ALLOWED_ROLLBACK_ROWS = frozenset({"all", "way_back_unapproved_exits_cleanly"})
SENTINEL_FILE_REL = Path("state/macgate-sentinel.json")
_COMP = r"(?:0|[1-9][0-9]{0,3})"
STABLE_TAG_RE = re.compile(rf"\Av({_COMP}\.{_COMP}\.{_COMP})\Z")
RC_TAG_RE = re.compile(rf"\Agh-v({_COMP}\.{_COMP}\.{_COMP})rc([1-9][0-9]{{0,3}})\Z")


@dataclass(frozen=True)
class ReleaseSpec:
    tag: str; mode: str; sort_key: tuple[int, int, int, int, int]
    desktop_version: str; package_version: str; dmg_url: str


class GateError(Exception):
    def __init__(self, code: str, classification: str, detail: Any = None) -> None:
        super().__init__(f"{classification}:{code}")
        self.code, self.classification, self.detail = code, classification, detail


class RowCleanupError(GateError):
    """The clean-up after a row failed. What the row itself had shown stands beside it."""

    def __init__(self, err: GateError, row_result: dict[str, Any], row_error: BaseException | None) -> None:
        super().__init__(err.code, err.classification, err.detail)
        self.row_result, self.row_error = row_result, row_error


def parse_release_tag(tag: str, invalid_code: str = "invalid_release_tag") -> ReleaseSpec:
    if not isinstance(tag, str):
        raise GateError(invalid_code, "input_error")
    stable, rc = STABLE_TAG_RE.fullmatch(tag), RC_TAG_RE.fullmatch(tag)
    match = stable or rc
    if not match:
        raise GateError(invalid_code, "input_error")
    core = match.group(1)
    major, minor, patch = (int(p) for p in core.split("."))
    rc_num = int(rc.group(2)) if rc else 0
    desktop_ver, pkg_ver = (f"{core}-rc.{rc_num}", f"{core}rc{rc_num}") if rc else (core, core)
    dmg_url = f"{intel_smoke.GH_DOWNLOAD}/{tag}/Avibe_{desktop_ver}_{intel_smoke.ARM}.dmg"
    return ReleaseSpec(tag, "rc" if rc else "stable", (major, minor, patch, 0 if rc else 1, rc_num), desktop_ver, pkg_ver, dmg_url)


def plan_self_update(previous_tag: str, target_tag: str) -> dict[str, Any]:
    prev, target = parse_release_tag(previous_tag, "invalid_previous_tag"), parse_release_tag(target_tag, "invalid_target_tag")
    if target.sort_key <= prev.sort_key:
        raise GateError("target_not_forward_from_previous", "input_error")
    action = "rc_explicit_check" if prev.mode == "rc" else ("prerelease_opt_in" if target.mode == "rc" else "stable_explicit_check")
    return {"previous": prev, "target": target, "check_action": action}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def _is_pid_running(pid: int, proc: subprocess.Popen[bytes] | None = None) -> bool:
    if proc is not None and proc.pid == pid and proc.poll() is not None:
        return False
    return base.pid_alive(pid)


_IPC_DEPENDENCIES = "/api/dependencies?id=avault&id=model-hub-engine"
_IPC_SETUP_PATHS = {
    _IPC_DEPENDENCIES, "/api/csrf-token", "/api/models/sources", "/api/models/agents/vibey/sources",
    "/api/models/agents/vibey/models", "/api/models/agents/vibey/models/candidates",
}


def _ipc_setup_error(method: str, path: str, status: int | None, reason: str) -> GateError:
    # Only known routes may appear in the artifact. Never include a payload, cookie or exception text.
    return GateError("ipc_source_setup", "product_failure", {
        "method": method if method in ("GET", "POST", "PUT") else "unknown",
        "path": path.partition("?")[0] if path in _IPC_SETUP_PATHS else "unknown",
        "status": status, "reason": reason,
    })


def _wait_ipc_dependencies(request: Callable) -> None:
    # Desktop reconciles these in the background *after* serving requests. Poll status, never replay creation.
    deadline = time.monotonic() + 180
    while True:
        status, body = request("GET", _IPC_DEPENDENCIES)
        rows = body.get("deps")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise _ipc_setup_error("GET", _IPC_DEPENDENCIES, status, "invalid_dependencies")
        ready = {row.get("id") for row in rows if row.get("installed") is True and row.get("status") == "ready"
                 and isinstance(row.get("id"), str)}
        if {"avault", "model-hub-engine"} <= ready:
            return
        if time.monotonic() >= deadline:
            reason = "helper_not_ready" if "avault" not in ready else "engine_not_ready"
            raise _ipc_setup_error("GET", _IPC_DEPENDENCIES, status, reason)
        time.sleep(2)


def _local_request(
    method: str, path: str, payload: dict[str, Any] | None = None, *, ipc_setup: bool = False,
) -> tuple[int, dict[str, Any]]:
    if ipc_setup and (path not in _IPC_SETUP_PATHS or method not in ("GET", "POST", "PUT")):
        raise _ipc_setup_error(method, path, None, "unexpected_route")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "Host": f"127.0.0.1:{PORT}", "Origin": f"http://127.0.0.1:{PORT}"}
    if method.upper() != "GET":
        st_c, csrf = _local_request("GET", "/api/csrf-token", ipc_setup=ipc_setup)
        if st_c == 200 and isinstance(csrf.get("csrf_token"), str) and csrf["csrf_token"]:
            headers.update({"Cookie": f"vibe_csrf_token={csrf['csrf_token']}", "X-Vibe-CSRF-Token": csrf["csrf_token"]})
        elif ipc_setup:
            raise _ipc_setup_error("GET", "/api/csrf-token", st_c, "missing_csrf")
    if body is not None:
        headers["Content-Type"] = "application/json"
    # Cold source discovery and engine startup can outlast a sentinel lookup.
    conn = HTTPConnection("127.0.0.1", PORT, timeout=60.0 if ipc_setup else 10.0)
    status = None
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        if ipc_setup and not 200 <= status < 300:
            raise _ipc_setup_error(method, path, status, "http")
        raw = resp.read(2 * 1024 * 1024)
        parsed = json.loads(raw) if raw else {}
        if ipc_setup and not isinstance(parsed, dict):
            raise _ipc_setup_error(method, path, status, "invalid_object")
        return status, parsed if isinstance(parsed, dict) else {"data": parsed}
    except (OSError, HTTPException, ValueError) as exc:
        if ipc_setup:
            reason = "timeout" if isinstance(exc, TimeoutError) else "invalid_json" if isinstance(exc, ValueError) else "transport"
            raise _ipc_setup_error(method, path, status, reason) from None
        return 0, {}
    finally:
        conn.close()


def _classify_case_cmd(cmd: str, app_bins: set[str], *, env_matched: bool = False) -> tuple[str, str | None]:
    m = re.search(r"trees\.noindex/([^/\s]+)/([^/\s]+)", cmd)
    is_app_bin = any(b in cmd for b in app_bins) or (env_matched and "/Avibe.app/Contents/MacOS/avibe-desktop" in cmd)
    role = (
        "desktop_app" if (is_app_bin and "WebKit" not in cmd)
        else "runtime_ui" if (m and "vibe.ui_server" in cmd and "run_ui_server" in cmd)
        else "runtime_service" if (m and ("service_main.py" in cmd or re.search(r"(?:^|\s|/)main\.py(?:\s|$)", cmd)))
        else "other"
    )
    return role, (f"{m.group(1)}/{m.group(2)}" if m else None)


def _sanitize_case_text(text: str, case_root: Path, limit: int = 240) -> str:
    out = text
    for root in sorted({str(case_root.resolve()), str(case_root)}, key=len, reverse=True):
        out = out.replace(root, "<case_root>")
    return out[:limit]


def _pids_matching_case_env_snapshot(roots: set[str]) -> set[int] | None:
    """Find Avibe desktop PIDs belonging to this isolated row even if macOS ran
    them outside `<case_root>` (for example from `/private/var/folders/.../AppTranslocation/`).
    Returns `None` when `/bin/ps` fails or times out so fail-closed checks never treat
    a snapshot error as confirmed absence. Never returns or logs raw environment strings."""
    try:
        cp = subprocess.run(
            ["/bin/ps", "-axE", "-o", "pid=,command="],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    patterns = [
        re.compile(rf"(?:^|\s)(?:AVIBE_HOME={re.escape(r)}/h/\.avibe|HOME={re.escape(r)}/h)(?:\s|$)")
        for r in roots
    ]
    matched: set[int] = set()
    for line in cp.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid, rest = int(parts[0]), parts[1]
        if pid == os.getpid() or "/Avibe.app/Contents/MacOS/avibe-desktop" not in rest or "WebKit" in rest:
            continue
        if any(pat.search(rest) for pat in patterns):
            matched.add(pid)
    return matched


def _pids_matching_case_env(roots: set[str]) -> set[int]:
    return _pids_matching_case_env_snapshot(roots) or set()


def _ps_case(case_root: Path) -> list[dict[str, Any]]:
    roots = {str(case_root), str(case_root.resolve())}
    app_bins = {f"{r}/Applications/Avibe.app/Contents/MacOS/avibe-desktop" for r in roots}
    env_matched = _pids_matching_case_env(roots)
    out = intel_smoke.command("/bin/ps", "-axo", "pid=,ppid=,pgid=,command=").decode("utf-8", errors="replace")
    rows: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4 or not all(p.isdigit() for p in parts[:3]):
            continue
        pid, cmd = int(parts[0]), parts[3]
        in_env = pid in env_matched
        if pid == os.getpid() or (not in_env and not any(r in cmd for r in roots)):
            continue
        role, slot = _classify_case_cmd(cmd, app_bins, env_matched=in_env)
        rows.append({"pid": pid, "role": role, "runtime_slot": slot})
    return rows


_PS_CPUTIME_RE = re.compile(r"^(?:(?P<days>\d+)-)?(?:(?P<hours>\d+):)?(?P<mins>\d+):(?P<secs>\d{2})(?:\.(?P<frac>\d{1,6}))?$")


def _parse_ps_cputime_seconds(raw: str) -> float | None:
    """Strictly parse macOS `ps -o time=` (`MM:SS.cc`, `HH:MM:SS`, `D-HH:MM:SS`) into
    seconds, rejecting malformed/scientific/NaN or out-of-range fields as `None`."""
    text = (raw or "").strip()
    m = _PS_CPUTIME_RE.fullmatch(text)
    if not m:
        return None
    days_s, hours_s, mins_s, secs_s, frac_s = m.group("days", "hours", "mins", "secs", "frac")
    if days_s is not None and hours_s is None:
        return None
    days = int(days_s) if days_s is not None else 0
    hours = int(hours_s) if hours_s is not None else 0
    mins = int(mins_s)
    secs = int(secs_s)
    frac = int(frac_s) / (10 ** len(frac_s)) if frac_s is not None else 0.0
    if secs >= 60:
        return None
    if hours_s is not None and mins >= 60:
        return None
    if days_s is not None and hours >= 24:
        return None
    return round(days * 86400 + hours * 3600 + mins * 60 + secs + frac, 4)


def _ps_diag_snapshot(case_root: Path, *, require_env: bool = True) -> list[dict[str, Any]] | None:
    """Authoritative process snapshot for `case_root`. Returns `None` on `/bin/ps`
    error or timeout so callers can distinguish a failed snapshot from empty `[]`."""
    roots = {str(case_root), str(case_root.resolve())}
    app_bins = {f"{r}/Applications/Avibe.app/Contents/MacOS/avibe-desktop" for r in roots}
    env_matched_opt = _pids_matching_case_env_snapshot(roots)
    if require_env and env_matched_opt is None:
        return None
    env_matched = env_matched_opt or set()
    try:
        cp = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid=,pgid=,stat=,time=,etime=,lstart=,command="],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    out = cp.stdout.decode("utf-8", errors="replace")
    rows: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 11)
        if len(parts) < 12 or not all(p.isdigit() for p in parts[:3]):
            continue
        pid, ppid, stat, cputime, etime, lstart, cmd = (
            int(parts[0]),
            int(parts[1]),
            parts[3],
            parts[4],
            parts[5],
            " ".join(parts[6:11]),
            parts[11],
        )
        in_env = pid in env_matched
        if pid == os.getpid() or (not in_env and not any(r in cmd for r in roots)):
            continue
        role, slot = _classify_case_cmd(cmd, app_bins, env_matched=in_env)
        rows.append({
            "pid": pid,
            "ppid": ppid,
            "stat": stat,
            "cputime": cputime,
            "cputime_seconds": _parse_ps_cputime_seconds(cputime),
            "etime": etime,
            "lstart": lstart,
            "role": role,
            "runtime_slot": slot,
            "translocated": "/AppTranslocation/" in cmd,
            "command": _sanitize_case_text(cmd, case_root, 240),
        })
    return rows


def _ps_diag(case_root: Path) -> list[dict[str, Any]]:
    return _ps_diag_snapshot(case_root, require_env=False) or []


def _bootstrap_log_tail(home: Path, case_root: Path, max_lines: int = 40) -> list[str]:
    log_path = home / BOOTSTRAP_LOG_REL
    if not log_path.is_file():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [_sanitize_case_text(line, case_root, 300) for line in lines[-max_lines:]]


def _attach_bootstrap_log_tail(detail: Any, case_root: Path, *, max_lines: int = 40) -> Any:
    """Attach the sanitized tail of `bootstrap.log` to a failure detail payload when present."""
    if isinstance(detail, dict) and "bootstrap_log_tail" in detail:
        return detail
    tail = _bootstrap_log_tail(case_root / "h", case_root, max_lines=max_lines)
    if not tail:
        return detail
    if isinstance(detail, dict):
        return {**detail, "bootstrap_log_tail": tail}
    if detail is None:
        return {"bootstrap_log_tail": tail}
    return {"detail": detail, "bootstrap_log_tail": tail}


def _bootstrap_log_lines_after_spawn(home: Path, case_root: Path, *, max_lines: int = 40) -> list[str] | None:
    """Return sanitized non-empty `bootstrap.log` lines strictly after the last
    `update.restart` `outcome="spawned"` line, or `None` if the log/marker is absent."""
    log_path = home / BOOTSTRAP_LOG_REL
    if not log_path.is_file():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    spawn_idx = -1
    for idx, line in enumerate(lines):
        if "update.restart" in line and 'outcome="spawned"' in line:
            spawn_idx = idx
    if spawn_idx < 0:
        return None
    after = [_sanitize_case_text(line, case_root, 300) for line in lines[spawn_idx + 1 :] if line.strip()]
    return after[:max_lines]


def _core_services_ui_agent_windows(window_snapshot: str) -> list[str]:
    return [
        entry.strip()
        for entry in (window_snapshot or "").split(";")
        if entry.strip().startswith("CoreServicesUIAgent(")
    ]


def _read_quarantine_xattr(path: Path) -> str | None:
    if not path.exists() and not path.is_symlink():
        return None
    try:
        cp = subprocess.run(["/usr/bin/xattr", "-p", "com.apple.quarantine", str(path)], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    return cp.stdout.decode("utf-8", errors="replace").strip()


def _sample_pid_head(pid: int, max_lines: int = 40) -> str | None:
    try:
        cp = subprocess.run(["/usr/bin/sample", str(pid), "1", "1"], capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"sample_error:{type(exc).__name__}"
    if cp.returncode != 0:
        err = cp.stderr.decode("utf-8", errors="replace").strip()
        return f"sample_rc={cp.returncode}:{err[:200]}"
    lines = cp.stdout.decode("utf-8", errors="replace").splitlines()
    start = next((idx for idx, line in enumerate(lines) if line.startswith("Call graph:")), 0)
    return "\n".join(lines[start : start + max_lines])[:2400]


def _rollback_timeout_diag(sub_root: Path, app_dest: Path, home: Path) -> dict[str, Any]:
    details = _ps_diag(sub_root)
    app_pids = [r["pid"] for r in details if r["role"] == "desktop_app"][:2]
    win_snap = _window_snapshot()
    return {
        "process_details": details,
        "bootstrap_log_tail": _bootstrap_log_tail(home, sub_root, 40),
        "post_spawn_log_lines": _bootstrap_log_lines_after_spawn(home, sub_root),
        "windows": win_snap,
        "core_services_ui_agent_windows": _core_services_ui_agent_windows(win_snap),
        "app_quarantine": _read_quarantine_xattr(app_dest),
        "backup_quarantine": _read_quarantine_xattr(app_dest.parent / ROLLBACK_BACKUP_NAME),
        "desktop_samples": {str(pid): _sample_pid_head(pid) for pid in app_pids},
    }


def _wait_pid_exit(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not base.pid_alive(pid):
            return True
        time.sleep(0.25)
    return not base.pid_alive(pid)


def _probe_open_once(app_dest: Path, desktop_env: dict[str, str], timeout: float = 10.0) -> dict[str, Any]:
    proc = subprocess.Popen(
        ["/usr/bin/open", "-n", "-g", str(app_dest)],
        env=desktop_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _, stderr = proc.communicate(timeout=timeout)
        return {"result": "ok" if proc.returncode == 0 else f"rc={proc.returncode}", "stderr": stderr.decode("utf-8", errors="replace").strip()[:200]}
    except subprocess.TimeoutExpired:
        win = _window_snapshot()
        proc.kill()
        try:
            proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
        return {"result": "timeout", "windows_during_open": win}


def _probe_manual_recovery_after_hang(
    orig: dict[str, Any],
    sub_root: Path,
    home: Path,
    avibe_home: Path,
    desktop_env: dict[str, str],
    sentinel: dict[str, str],
    owned_pids: set[int],
    process_details: list[dict[str, Any]],
) -> dict[str, Any]:
    probe: dict[str, Any] = {}
    try:
        hung_apps = [r["pid"] for r in process_details if r["role"] == "desktop_app"]
        hung_app_set = set(hung_apps)
        child_others = [r["pid"] for r in process_details if r["role"] == "other" and r["runtime_slot"] is None and r["ppid"] in hung_app_set]
        probe["hung_app_pids"] = hung_apps
        probe["child_other_pids"] = child_others
        if not hung_apps:
            return probe
        hung_pid = hung_apps[0]
        try:
            probe["normal_quit_trigger"] = _osascript(_QUIT_TRIGGER_OSA, str(hung_pid), step="hang_normal_quit")
        except GateError as err:
            probe["normal_quit_trigger"] = f"error:{err.code}"
        if not _wait_pid_exit(hung_pid, 2.0):
            try:
                probe["normal_quit_dialog"] = _osascript(_QUIT_CLICK_OSA, str(hung_pid), "Keep Runtime running", step="hang_normal_quit_click")
            except GateError as err:
                probe["normal_quit_dialog"] = f"error:{err.code}"
        probe["normal_quit_exited"] = _wait_pid_exit(hung_pid, 6.0)
        if not probe["normal_quit_exited"]:
            _kill_quiet(hung_pid, 15)
            probe["sigterm_exited"] = _wait_pid_exit(hung_pid, 5.0)
        if base.pid_alive(hung_pid):
            _kill_quiet(hung_pid, 9)
            probe["sigkill_exited"] = _wait_pid_exit(hung_pid, 5.0)
        if base.pid_alive(hung_pid):
            probe["hung_pid_survived_sigkill"] = True
            probe["reopen_rc17_ok"] = False
            return probe
        for extra_pid in hung_apps[1:]:
            _kill_quiet(extra_pid, 9)
            _wait_pid_exit(extra_pid, 3.0)
        time.sleep(1.0)
        still_other = [pid for pid in child_others if base.pid_alive(pid)]
        probe["child_other_still_alive_after_app_kill"] = still_other
        for cpid in still_other:
            _kill_quiet(cpid, 9)
            _wait_pid_exit(cpid, 2.0)

        app_dest = orig["app"]
        probe["open_untouched"] = _probe_open_once(app_dest, desktop_env, timeout=10.0)
        open_spawned: list[int] = []
        if probe["open_untouched"]["result"] == "ok":
            open_wait = time.monotonic() + 5.0
            while time.monotonic() < open_wait and not open_spawned:
                open_spawned = [r["pid"] for r in _ps_case(sub_root) if r["role"] == "desktop_app"]
                if not open_spawned:
                    time.sleep(0.5)
        else:
            open_spawned = [r["pid"] for r in _ps_case(sub_root) if r["role"] == "desktop_app"]
        for spid in open_spawned:
            owned_pids.add(spid)

        if open_spawned:
            rec_pid = open_spawned[0]
            deadline = time.monotonic() + 90.0
            while time.monotonic() < deadline:
                st, ready = rc8._probe_ready_status(timeout=2.0)
                ver = intel_smoke.local_json("/api/version")
                if st == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == orig["runtime_id"] and intel_smoke.local_json("/health").get("status") == "ok" and ver.get("managed_by") == "desktop" and ver.get("current") == orig["spec"].package_version:
                    break
                time.sleep(1.0)
            else:
                raise GateError("manual_recovery_open_ready_timeout", "product_failure")
            if sum(1 for n in rc8._wait_for_workbench_ax(rec_pid, timeout=45.0) if n.in_web_area) < rc8.MIN_WORKBENCH_WEB_NODES:
                raise GateError("manual_recovery_workbench_not_hydrated", "product_failure")
            probe["reopen_method"] = "open"
        else:
            rec_proc = _launch_and_hydrate(orig, desktop_env, sub_root, owned_pids, "_manual_recovery")
            rec_pid = rec_proc.pid
            probe["reopen_method"] = "direct_binary"
        ps_rec = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], rec_pid)
        owned_pids.update((ps_rec["app"], ps_rec["service"], ps_rec["ui"]))
        probe["cleanup_after_reopen"] = assert_rollback_cleanup(app_dest, home, expect_rolled_back=True)
        probe["sentinel_preserved"] = _verify_sentinel(avibe_home, sentinel)
        probe["service_running"] = True
        probe["reopen_rc17_ok"] = True
    except Exception as exc:
        probe["reopen_rc17_ok"] = False
        probe["probe_error"] = f"{type(exc).__name__}:{str(exc)[:300]}"
    return probe


def evaluate_single_runtime(rows: list[dict[str, Any]], expected_slot_prefix: str, expected_app_pid: int | None = None) -> dict[str, Any]:
    app_pids = [r["pid"] for r in rows if r["role"] == "desktop_app"]
    svc_pids = [r["pid"] for r in rows if r["role"] == "runtime_service"]
    ui_pids = [r["pid"] for r in rows if r["role"] == "runtime_ui"]
    slots = sorted({r["runtime_slot"] for r in rows if r["runtime_slot"]})
    bad = [
        *(["desktop_app_count"] if len(app_pids) != 1 else []),
        *(["desktop_app_pid_mismatch"] if expected_app_pid is not None and app_pids != [expected_app_pid] else []),
        *(["runtime_service_count"] if len(svc_pids) != 1 else []),
        *(["runtime_ui_count"] if len(ui_pids) != 1 else []),
        *(["unexpected_runtime_slot"] if not slots or any(not s.startswith(expected_slot_prefix) for s in slots) else []),
    ]
    if bad:
        raise GateError("process_invariant_failed", "product_failure", {"problems": bad, "slots": slots})
    return {"app": app_pids[0], "service": svc_pids[0], "ui": ui_pids[0], "slots": slots}


def _prepare_env(case_root: Path, *, seed_workbench: bool = True) -> tuple[Path, Path, dict[str, str]]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, _, _, _, desktop_env = base._isolated_envs(case_root)
    case_d._seed_disable_auto_update(home)
    if seed_workbench:
        rc8._seed_workbench_config(avibe_home)
    return home, avibe_home, desktop_env


def _extract_unquarantined_app_from_verified_dmg(dmg: Path, extract_root: Path) -> Path:
    mount = extract_root / "mount"
    mount.mkdir(parents=True, exist_ok=True)
    app = extract_root / "Avibe.app"
    intel_smoke.command(
        "/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount, dmg
    )
    try:
        intel_smoke.command("/usr/bin/ditto", mount / "Avibe.app", app, timeout=90)
    finally:
        base._detach_dmg(mount)
        shutil.rmtree(mount, ignore_errors=True)
    intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", app, timeout=90)
    if _read_quarantine_xattr(app) is not None:
        raise GateError("unquarantined_extract_unexpectedly_quarantined", "product_failure")
    return app


def _extract_signed_app(
    spec: ReleaseSpec,
    dl_dir: Path,
    extract_root: Path,
    *,
    token: str | None,
    quarantine_mode: str = "unapproved",
) -> dict[str, Any]:
    if quarantine_mode not in {"none", "approved", "unapproved"}:
        raise GateError("invalid_quarantine_mode", "input_error", {"quarantine_mode": quarantine_mode})
    tag_dir = dl_dir / f"verify-{spec.tag}"
    tag_dir.mkdir(parents=True, exist_ok=True)
    digest = base.signed_digest_for_tag(spec.tag, intel_smoke.ARM, tag_dir, token=token)
    dmg = intel_smoke.verified_dmg(spec.tag, intel_smoke.ARM, digest, tag_dir)
    shutil.rmtree(extract_root, ignore_errors=True)
    extract_root.mkdir(parents=True)
    ts_hex = f"{int(time.time()):x}"
    if quarantine_mode == "none":
        verify_root = extract_root.parent / f".verify-{extract_root.name}"
        shutil.rmtree(verify_root, ignore_errors=True)
        verify_root.mkdir(parents=True)
        try:
            _, verified_binary, manifest = base._verify_extracted_app(dmg, spec.desktop_version, f"0081;{ts_hex};Safari;", verify_root, None)
            verified_sha = base.sha256_file(verified_binary)
            rel_binary = verified_binary.relative_to(verify_root / "Avibe.app")
        finally:
            shutil.rmtree(verify_root, ignore_errors=True)
        app = _extract_unquarantined_app_from_verified_dmg(dmg, extract_root)
        binary = app / rel_binary
        binary_sha = base.sha256_file(binary)
        if binary_sha != verified_sha:
            raise GateError("unquarantined_extract_binary_sha256_mismatch", "product_failure")
    else:
        # 01c1 carries both Finder-moved (0x0100, clears App Translocation) and
        # user-approved (0x0040, clears first-open Gatekeeper prompt), matching a
        # real user who dragged Avibe.app from the DMG into /Applications and opened it once.
        flag = "01c1" if quarantine_mode == "approved" else "0081"
        app, binary, manifest = base._verify_extracted_app(dmg, spec.desktop_version, f"{flag};{ts_hex};Safari;", extract_root, None)
        binary_sha = base.sha256_file(binary)
    rid = str(manifest["archive_sha256"])
    return {
        "spec": spec,
        "dmg_sha256": digest,
        "app": app,
        "binary": binary,
        "binary_sha256": binary_sha,
        "manifest": manifest,
        "runtime_id": rid,
        "slot_prefix": f"{manifest['runtime_version']}/{rid[:16]}",
        "quarantine_mode": quarantine_mode,
        "initial_app_quarantine": _read_quarantine_xattr(app),
    }


def _launch_and_hydrate(
    bundle: dict[str, Any],
    env: dict[str, str],
    case_root: Path,
    owned_pids: set[int],
    suffix: str = "",
    *,
    on_poll: Callable[[int], None] | None = None,
    wait_ax: Callable[[int], None] | None = None,
) -> subprocess.Popen[bytes]:
    proc = subprocess.Popen([str(bundle["binary"])], cwd=case_root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    owned_pids.add(proc.pid)
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise GateError(f"app_exited_early{suffix}", "product_failure", {"rc": proc.returncode})
        if on_poll is not None:
            on_poll(proc.pid)
        st, ready = rc8._probe_ready_status(timeout=2.0)
        if on_poll is not None:
            on_poll(proc.pid)
        if st == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == bundle["runtime_id"]:
            ver = intel_smoke.local_json("/api/version")
            if intel_smoke.local_json("/health").get("status") == "ok" and ver.get("managed_by") == "desktop" and ver.get("current") == bundle["spec"].package_version:
                break
        time.sleep(1.0)
    else:
        raise GateError(f"runtime_ready_timeout{suffix}", "product_failure")
    if wait_ax is not None:
        wait_ax(proc.pid)
    elif sum(1 for n in rc8._wait_for_workbench_ax(proc.pid, timeout=45.0) if n.in_web_area) < rc8.MIN_WORKBENCH_WEB_NODES:
        raise GateError(f"workbench_not_hydrated{suffix}", "product_failure")
    return proc


def _create_sentinel(avibe_home: Path, tag: str) -> dict[str, str]:
    proj_dir = avibe_home / "state/macgate-project"
    proj_dir.mkdir(parents=True, exist_ok=True)
    st_p, p_body = _local_request("POST", "/api/projects", {"folder_path": str(proj_dir), "display_name": "MacGate Sentinel Project"})
    proj = p_body.get("project") if isinstance(p_body.get("project"), dict) else p_body
    pid = str(proj["id"]) if st_p in (200, 201) and isinstance(proj, dict) and proj.get("id") else ""
    title = f"MacGate Sentinel {tag}-{int(time.time())}"
    st_s, s_body = _local_request("POST", "/api/sessions", {"project_id": pid, "title": title}) if pid else (0, {})
    sess = s_body.get("session") if isinstance(s_body.get("session"), dict) else s_body
    sid = str(sess["id"]) if st_s in (200, 201) and isinstance(sess, dict) and sess.get("id") else ""
    if not sid:
        raise GateError("sentinel_create_failed", "product_failure")
    sfile = avibe_home / SENTINEL_FILE_REL
    sfile.write_text(json.dumps({"session_id": sid, "title": title}, sort_keys=True) + "\n", encoding="utf-8")
    return {"session_id": sid, "title": title, "file_sha256": base.sha256_file(sfile)}


def _verify_sentinel(avibe_home: Path, sentinel: dict[str, str]) -> dict[str, bool]:
    sfile = avibe_home / SENTINEL_FILE_REL
    file_ok = sfile.is_file() and base.sha256_file(sfile) == sentinel["file_sha256"]
    st, body = _local_request("GET", f"/api/sessions/{sentinel['session_id']}")
    sess = body.get("session") if isinstance(body.get("session"), dict) else body
    api_ok = st == 200 and isinstance(sess, dict) and sess.get("title") == sentinel["title"]
    db, sqlite_ok = avibe_home / "state/vibe.sqlite", False
    if db.is_file():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT title FROM agent_sessions WHERE id = ?", (sentinel["session_id"],)).fetchone()
            sqlite_ok = bool(row and row[0] == sentinel["title"])
        finally:
            conn.close()
    if not (file_ok and api_ok and sqlite_ok):
        raise GateError("sentinel_data_not_preserved", "product_failure")
    return {"file_ok": file_ok, "api_ok": api_ok, "sqlite_ok": sqlite_ok}


def _click_ax(pid: int, step: str, predicate: Any, *, verify_after: Any = None, timeout: float = 20.0) -> str:
    if not ax_helper.is_ax_trusted():
        raise GateError("ax_not_trusted", "automation_click_failure", {"step": step})
    ax_helper.activate_app(pid)
    time.sleep(0.3)
    rt, deadline = ax_helper._rt(), time.monotonic() + timeout
    while time.monotonic() < deadline:
        app_el = int(rt.ax.AXUIElementCreateApplication(pid))
        if not app_el:
            time.sleep(0.5)
            continue
        pairs = rt.walk_with_refs(app_el)
        try:
            for node, ref in pairs:
                if not predicate(node):
                    continue
                outcome = ax_helper.dispatch_click_strategy(
                    node=node,
                    perform_ax_press=lambda r=ref: rt.perform_action(r, "AXPress"),
                    perform_cgevent_click=rt.cgevent_click,
                    verify_effect=(lambda: (time.sleep(1.5), bool(verify_after(ax_helper.walk_app_ax_tree(pid))))[1]) if verify_after else None,
                )
                if outcome.get("clicked"):
                    return str(outcome.get("method"))
                break
        finally:
            for _, ref in pairs:
                rt.cf.CFRelease(ref)
            rt.cf.CFRelease(app_el)
        time.sleep(0.7)
    raise GateError(f"{step}_click_failed", "automation_click_failure", {"step": step})


def _osascript(script: str, *args: str, step: str = "osascript") -> str:
    try:
        cp = subprocess.run(["/usr/bin/osascript", "-", *args], input=script.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False)
    except subprocess.TimeoutExpired as exc:
        raise GateError(f"{step}_osascript_timeout", "automation_click_failure", {"step": step, "timeout_seconds": exc.timeout}) from exc
    out = cp.stdout.decode("utf-8", errors="replace").strip()
    err = cp.stderr.decode("utf-8", errors="replace").strip()
    if cp.returncode != 0:
        raise GateError(f"{step}_osascript_failed", "automation_click_failure", {"step": step, "returncode": cp.returncode, "stderr": err[:400], "stdout": out[:200]})
    return out


_QUIT_TRIGGER_OSA = (
    "on run argv\n"
    "  set tPid to (item 1 of argv) as integer\n"
    '  tell application "System Events"\n'
    "    set ps to (every process whose unix id is tPid)\n"
    '    if (count of ps) is 0 then return "gone"\n'
    "    set p to item 1 of ps\n"
    "    set frontmost of p to true\n"
    "    delay 0.4\n"
    "    try\n"
    "      set m to menu bar item 2 of menu bar 1 of p\n"
    "      click m\n"
    "      delay 0.3\n"
    '      click menu item "Quit Avibe" of menu 1 of m\n'
    '      return "clicked_menu"\n'
    "    on error\n"
    '      keystroke "q" using command down\n'
    '      return "keystroke_cmd_q"\n'
    "    end try\n"
    "  end tell\n"
    "end run\n"
)
_QUIT_CLICK_OSA = 'on run argv\n  set tPid to (item 1 of argv) as integer\n  set lbl to (item 2 of argv) as text\n  tell application "System Events"\n    set ps to (every process whose unix id is tPid)\n    if (count of ps) is 0 then return "gone"\n    repeat with w in windows of (item 1 of ps)\n      if exists button lbl of w then\n        click button lbl of w\n        return "clicked_window"\n      end if\n      repeat with s in sheets of w\n        if exists button lbl of s then\n          click button lbl of s\n          return "clicked_sheet"\n        end if\n      end repeat\n    end repeat\n    repeat with unc in (every process whose name is "UserNotificationCenter")\n      repeat with w in windows of unc\n        set hit to false\n        try\n          repeat with txt in static texts of w\n            if (value of txt as text) contains "Quit Avibe" then set hit to true\n          end repeat\n        end try\n        if hit and (exists button lbl of w) then\n          click button lbl of w\n          return "clicked_unc"\n        end if\n      end repeat\n    end repeat\n    return "not_found"\n  end tell\nend run\n'
_WINDOW_DIAG_OSA = (
    'tell application "System Events"\n'
    '  set diag to ""\n'
    "  repeat with p in every process\n"
    "    try\n"
    "      set wc to (count of windows of p)\n"
    "      if wc > 0 then\n"
    '        set diag to diag & (name of p as text) & "(" & (unix id of p as text) & ",front=" & (frontmost of p as text) & "):"\n'
    "        repeat with w in windows of p\n"
    '          set diag to diag & "[" & (name of w as text) & "]"\n'
    "        end repeat\n"
    '        set diag to diag & "; "\n'
    "      end if\n"
    "    end try\n"
    "  end repeat\n"
    "  return diag\n"
    "end tell\n"
)


_GATEKEEPER_OPEN_CLICK_OSA = (
    'tell application "System Events"\n'
    '  if not (exists process "CoreServicesUIAgent") then return "no_process"\n'
    '  tell process "CoreServicesUIAgent"\n'
    '    set seen to ""\n'
    "    repeat with w in windows\n"
    '      try\n'
    '        set seen to seen & "[" & (name of w as text) & ":"\n'
    '      end try\n'
    "      repeat with b in buttons of w\n"
    '        set btnName to ""\n'
    '        try\n'
    '          set btnName to (name of b) as text\n'
    '        end try\n'
    '        set seen to seen & btnName & ","\n'
    '        if btnName is "Open" or btnName is "Open Anyway" then\n'
    "          click b\n"
    '          return "clicked_window:" & btnName\n'
    "        end if\n"
    "      end repeat\n"
    "      repeat with s in sheets of w\n"
    "        repeat with b in buttons of s\n"
    '          set btnName to ""\n'
    '          try\n'
    '            set btnName to (name of b) as text\n'
    '          end try\n'
    '          set seen to seen & btnName & ","\n'
    '          if btnName is "Open" or btnName is "Open Anyway" then\n'
    "            click b\n"
    '            return "clicked_sheet:" & btnName\n'
    "          end if\n"
    "        end repeat\n"
    "      end repeat\n"
    "      repeat with g in groups of w\n"
    "        repeat with b in buttons of g\n"
    '          set btnName to ""\n'
    '          try\n'
    '            set btnName to (name of b) as text\n'
    '          end try\n'
    '          set seen to seen & btnName & ","\n'
    '          if btnName is "Open" or btnName is "Open Anyway" then\n'
    "            click b\n"
    '            return "clicked_group:" & btnName\n'
    "          end if\n"
    "        end repeat\n"
    "      end repeat\n"
    '      set seen to seen & "];"\n'
    "    end repeat\n"
    '    return "no_open_button:" & seen\n'
    "  end tell\n"
    "end tell\n"
)


def _click_gatekeeper_open_dialog(*, timeout: float = 10.0, poll_interval: float = 0.5) -> str:
    """Attempt to click Open / Open Anyway on a live `CoreServicesUIAgent` prompt."""
    deadline = time.monotonic() + timeout
    last_result = "no_process"
    while True:
        try:
            last_result = _osascript(_GATEKEEPER_OPEN_CLICK_OSA, step="gatekeeper_open_click")
        except GateError as err:
            last_result = f"osascript_error:{err.code}"
        if last_result.startswith("clicked_"):
            return last_result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return last_result
        time.sleep(min(poll_interval, remaining))


def _window_snapshot() -> str:
    try:
        return _osascript(_WINDOW_DIAG_OSA, step="window_diag")[:1000]
    except GateError as err:
        return f"diag_error:{err.code}:{err.detail}"


def _wait_step(pred: Any, timeout: float, step: str, case_root: Path) -> None:
    try:
        intel_smoke.wait_for(pred, timeout)
    except TimeoutError as exc:
        raise GateError(f"{step}_timeout", "product_failure", {"step": step, "timeout_seconds": timeout, "processes": _ps_case(case_root)}) from exc


def _quit_via_dialog(pid: int, choice_label: str, step: str, case_root: Path, proc: subprocess.Popen[bytes] | None = None) -> str:
    ax_helper.activate_app(pid)
    time.sleep(0.4)
    trigger_res = _osascript(_QUIT_TRIGGER_OSA, str(pid), step=f"{step}_trigger")
    deadline, method, last_probe = time.monotonic() + 18.0, "", ""
    while time.monotonic() < deadline and not method:
        if not _is_pid_running(pid, proc):
            method = "exited_without_dialog"
        else:
            last_probe = _osascript(_QUIT_CLICK_OSA, str(pid), choice_label, step=f"{step}_click")
            if last_probe in {"clicked_window", "clicked_sheet", "clicked_unc", "gone"}:
                method = f"osascript:{last_probe}"
            else:
                time.sleep(0.8)
    if not method:
        raise GateError(f"{step}_quit_dialog_not_found", "automation_click_failure", {"step": step, "trigger": trigger_res, "last_probe": last_probe, "processes": _ps_case(case_root), "windows": _window_snapshot()})
    _wait_step(lambda: not _is_pid_running(pid, proc), 35, f"{step}_app_exit", case_root)
    return method


def _wait_zero_case_processes(case_root: Path, step: str = "zero_case_processes", timeout: float = 45.0) -> None:
    _wait_step(lambda: not any(r["role"] in {"desktop_app", "runtime_service", "runtime_ui"} for r in _ps_case(case_root)), timeout, step, case_root)


def _kill_quiet(pid: int, sig: int) -> None:
    try: os.kill(pid, sig)
    except OSError: pass


def _end_case_processes(case_root: Path, belongs: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """TERM, then KILL, until none is left. Returns whom it found."""
    found: dict[int, dict[str, Any]] = {}
    for sig in (15, 9, 9):
        rows = [r for r in _ps_case(case_root) if belongs(r)]
        if not rows:
            break
        for row in rows:
            found[row["pid"]] = row
            _kill_quiet(row["pid"], sig)
        time.sleep(1.5)
    return list(found.values())


def _cleanup_case(case_root: Path, home: Path, manifests: list[dict[str, Any]], desktop_env: dict[str, str], owned_pids: set[int]) -> None:
    # The App first: an open App starts a stopped Avibe again after three missed answers.
    _end_case_processes(case_root, lambda r: r["role"] == "desktop_app" and r["pid"] in owned_pids)
    for manifest in manifests:
        try: intel_smoke.stop_bundled_runtime(home, manifest, desktop_env)
        except Exception: pass
    _end_case_processes(case_root, lambda r: r["role"] in {"desktop_app", "runtime_service", "runtime_ui"} and r["pid"] in owned_pids)


def run_relaunch(target_tag: str, case_root: Path, dl_dir: Path, *, token: str | None) -> dict[str, Any]:
    spec = parse_release_tag(target_tag, "invalid_target_tag")
    home, avibe_home, desktop_env = _prepare_env(case_root)
    bundle = _extract_signed_app(spec, dl_dir, case_root / "Applications", token=token)
    owned_pids: set[int] = set()
    try:
        proc = _launch_and_hydrate(bundle, desktop_env, case_root, owned_pids)
        ps = evaluate_single_runtime(_ps_case(case_root), bundle["slot_prefix"], proc.pid)
        owned_pids.update((ps["app"], ps["service"], ps["ui"]))
        sentinel, cycles = _create_sentinel(avibe_home, spec.tag), []
        for name, choice, keep in (("cycle_1_keep", "Keep Runtime running", True), ("cycle_2_keep", "Keep Runtime running", True), ("cycle_3_stop", "Quit and stop Runtime", False)):
            method = _quit_via_dialog(ps["app"], choice, name, case_root, proc)
            if keep:
                time.sleep(1.0)
                if not (base.pid_alive(ps["service"]) and base.pid_alive(ps["ui"])):
                    raise GateError("runtime_died_on_keep_quit", "product_failure", {"cycle": name, "processes": _ps_case(case_root)})
            else:
                _wait_zero_case_processes(case_root, f"{name}_zero_processes")
                _wait_step(lambda: not intel_smoke.occupied(), 20, f"{name}_port_release", case_root)
            proc = _launch_and_hydrate(bundle, desktop_env, case_root, owned_pids, "_relaunch")
            ps_next = evaluate_single_runtime(_ps_case(case_root), bundle["slot_prefix"], proc.pid)
            owned_pids.update((ps_next["app"], ps_next["service"], ps_next["ui"]))
            if keep and (ps_next["service"] != ps["service"] or ps_next["ui"] != ps["ui"]):
                raise GateError("keep_relaunch_replaced_runtime", "product_failure", {"before": ps, "after": ps_next})
            if not keep and (base.pid_alive(ps["service"]) or base.pid_alive(ps["ui"])):
                raise GateError("old_runtime_pids_still_alive", "product_failure", {"before": ps, "processes": _ps_case(case_root)})
            cycles.append({"cycle": name, "quit_choice": choice, "quit_method": method, "kept_runtime": keep, "sentinel": _verify_sentinel(avibe_home, sentinel)})
            ps = ps_next
        _quit_via_dialog(ps["app"], "Quit and stop Runtime", "final_stop", case_root, proc)
        _wait_zero_case_processes(case_root, "final_stop_zero_processes")
        return {"case": "a_relaunch", "target_tag": spec.tag, "dmg_sha256": bundle["dmg_sha256"], "runtime_id": bundle["runtime_id"], "cycles": cycles}
    finally:
        _cleanup_case(case_root, home, [bundle["manifest"]], desktop_env, owned_pids)


def _bundle_short_version(app_dest: Path) -> str | None:
    plist = app_dest / "Contents/Info.plist"
    if not plist.is_file():
        return None
    try:
        val = plistlib.loads(plist.read_bytes()).get("CFBundleShortVersionString")
        return str(val) if isinstance(val, str) else None
    except Exception:
        return None


def _rollback_leftovers(app_dest: Path, home: Path) -> dict[str, Any]:
    parent = app_dest.parent
    backup = parent / ROLLBACK_BACKUP_NAME
    staging = sorted(p.name for p in parent.iterdir() if p.name.startswith(".avibe-update-")) if parent.is_dir() else []
    rec_path = home / UPDATE_ROLLBACK_REL
    return {
        "backup_exists": backup.exists() or backup.is_symlink(),
        "staging_dirs": staging,
        "record_exists": rec_path.exists() or rec_path.is_symlink(),
        "record": _read_json(rec_path) if rec_path.is_file() else None,
    }


def assert_rollback_cleanup(
    app_dest: Path,
    home: Path,
    *,
    expect_rolled_back: bool,
    timeout: float = 20.0,
    on_poll: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    snap: dict[str, Any] = {}
    while True:
        if on_poll is not None:
            on_poll()
        snap = _rollback_leftovers(app_dest, home)
        rec_ok = (
            (isinstance(snap["record"], dict) and snap["record"].get("state") == "rolled_back")
            if expect_rolled_back
            else (not snap["record_exists"])
        )
        if not snap["backup_exists"] and not snap["staging_dirs"] and rec_ok:
            if on_poll is not None:
                on_poll()
            return snap
        if time.monotonic() >= deadline:
            raise GateError("rollback_leftovers_not_cleaned", "product_failure", snap)
        time.sleep(0.5)


def plant_runtime_tree_obstacle(home: Path, target_runtime_version: str) -> Path:
    if not target_runtime_version or "/" in target_runtime_version or "\\" in target_runtime_version or target_runtime_version in {".", ".."}:
        raise GateError("invalid_runtime_version_obstacle", "input_error", {"runtime_version": target_runtime_version})
    trees_dir = home / RUNTIME_TREES_REL
    trees_dir.mkdir(parents=True, exist_ok=True)
    obstacle = trees_dir / target_runtime_version
    if obstacle.exists() or obstacle.is_symlink():
        raise GateError("runtime_tree_obstacle_already_exists", "product_failure", {"path": str(obstacle)})
    obstacle.write_bytes(b"")
    return obstacle


def stamp_incompatible_database(avibe_home: Path, *, epoch_bump: int = 10, revision: str = "20990101_0002") -> str:
    db = avibe_home / "state/vibe.sqlite"
    if not db.is_file():
        raise GateError("sqlite_db_missing_for_stamp", "product_failure", {"path": str(db)})
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT value_json FROM state_meta WHERE key = 'compatibility_epoch'").fetchone()
        if not row:
            raise GateError("compatibility_epoch_missing", "product_failure")
        current_epoch = int(json.loads(str(row[0])))
        cur_alembic = conn.execute("UPDATE alembic_version SET version_num = ?", (revision,))
        cur_epoch = conn.execute(
            "UPDATE state_meta SET value_json = ? WHERE key = 'compatibility_epoch'",
            (str(current_epoch + epoch_bump),),
        )
        if cur_alembic.rowcount < 1 or cur_epoch.rowcount != 1:
            raise GateError("incompatible_db_stamp_failed", "product_failure", {"alembic": cur_alembic.rowcount, "epoch": cur_epoch.rowcount})
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return base.sha256_file(db)


def set_config_setup_port(avibe_home: Path, port: int) -> None:
    cfg_path = avibe_home / "config/config.json"
    cfg = _read_json(cfg_path)
    if not isinstance(cfg, dict) or not cfg:
        raise GateError("config_missing_for_port_override", "product_failure", {"path": str(cfg_path)})
    ui = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
    ui["setup_port"] = int(port)
    cfg["ui"] = ui
    tmp = cfg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_path)


def bootstrap_log_has_rollback_decision(home: Path, decision: str) -> bool:
    return bootstrap_log_has_event(home, "update.rollback", f'decision="{decision}"')


def bootstrap_log_has_event(home: Path, event: str, marker: str) -> bool:
    log_path = home / BOOTSTRAP_LOG_REL
    if not log_path.is_file():
        return False
    needle = f" {event} "
    try:
        return any(needle in line and marker in line for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return False


def _lingering_row_open_pids(sub_root: Path, owned_pids: set[int]) -> list[int] | None:
    """Return lingering row-scoped `/usr/bin/open` or child-other PIDs, or `None`
    when the `ps` snapshot itself failed so callers never mistake an error for absence."""
    rows = _ps_diag_snapshot(sub_root, require_env=False)
    if rows is None:
        return None
    return [
        r["pid"]
        for r in rows
        if r["role"] == "other"
        and r["runtime_slot"] is None
        and (r["ppid"] in owned_pids or "/usr/bin/open " in r["command"])
    ]


def _cleanup_rollback_row(
    row_name: str,
    sub_root: Path,
    home: Path,
    manifests: list[dict[str, Any]],
    desktop_env: dict[str, str],
    owned_pids: set[int],
    row_result: dict[str, Any],
) -> None:
    """Runs in the row's `finally`: neither what the row returns nor what it raises may be lost to it."""
    row_error = sys.exc_info()[1]
    try:
        _cleanup_rollback_row_processes(row_name, sub_root, home, manifests, desktop_env, owned_pids, row_result)
    except Exception as exc:
        err = exc if isinstance(exc, GateError) else GateError(type(exc).__name__, "unexpected_error", {"message": str(exc)[:400]})
        raise RowCleanupError(err, row_result, row_error) from exc


def _cleanup_rollback_row_processes(
    row_name: str,
    sub_root: Path,
    home: Path,
    manifests: list[dict[str, Any]],
    desktop_env: dict[str, str],
    owned_pids: set[int],
    row_result: dict[str, Any],
) -> None:
    try:
        owned_pids.update(r["pid"] for r in _ps_case(sub_root) if r["role"] in {"desktop_app", "runtime_service", "runtime_ui"})
        _cleanup_case(sub_root, home, manifests, desktop_env, owned_pids)
        for sig in (15, 9):
            lingering = _lingering_row_open_pids(sub_root, owned_pids)
            if lingering == []:
                break
            if lingering is None:
                time.sleep(0.5)
                continue
            for pid in lingering:
                _kill_quiet(pid, sig)
            time.sleep(0.5)
        # A start the App had begun goes on without it, so whatever runs from the row's own
        # Runtime is ended too, and named in the report: nothing should be left by now.
        late = _end_case_processes(sub_root, lambda r: r["role"] in {"desktop_app", "runtime_service", "runtime_ui"} or r["runtime_slot"] is not None)
        if late and row_result:
            row_result["ended_after_stop"] = sorted(f"{r['role']} {r['runtime_slot']}" for r in late)
    finally:
        _wait_zero_case_processes(sub_root, f"{row_name}_cleanup")
        _wait_step(
            lambda: _lingering_row_open_pids(sub_root, owned_pids) == [],
            10.0,
            f"{row_name}_open_cleanup",
            sub_root,
        )
        _wait_step(lambda: not intel_smoke.occupied(), 20, f"{row_name}_port_release", sub_root)


class _DummyNonAvibeServer:
    def __init__(self) -> None:
        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = b"not-avibe\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _DummyNonAvibeServer:
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _trigger_self_update_install(
    prev_spec: ReleaseSpec,
    target_spec: ReleaseSpec,
    check_action: str,
    app_pid: int,
    status_path: Path,
    channel_path: Path,
) -> dict[str, str]:
    exact_ver = {f"v{prev_spec.package_version}".lower(), prev_spec.package_version.lower(), f"v{prev_spec.desktop_version}".lower(), prev_spec.desktop_version.lower()}
    open_m = _click_ax(app_pid, "open_updates_popover", lambda n: n.in_web_area and n.role in {"AXPopUpButton", "AXButton"} and any(_norm(lbl) in exact_ver for lbl in n.labels), verify_after=lambda nodes: any(k in rc8._web_area_joined(nodes) for k in ("version & updates", "get pre-release updates", "check for updates")))
    if check_action == "prerelease_opt_in":
        check_m = _click_ax(app_pid, "toggle_prereleases", lambda n: n.in_web_area and n.role in {"AXCheckBox", "AXButton", "AXSwitch"} and any("get pre-release updates" in _norm(lbl) for lbl in n.labels), verify_after=lambda _: _read_json(channel_path) == "test")
    else:
        check_m = _click_ax(app_pid, "click_check_for_updates", lambda n: n.in_web_area and n.role == "AXButton" and any("check for updates" in _norm(lbl) for lbl in n.labels))
    is_update_btn = lambda n: n.in_web_area and n.role == "AXButton" and n.center is not None and any(_norm(lbl) in {"update", "update this app"} for lbl in n.labels)  # noqa: E731
    offer_deadline = time.monotonic() + 90.0
    while time.monotonic() < offer_deadline:
        st = _read_json(status_path)
        if isinstance(st, dict) and st.get("phase") == "error":
            raise GateError("updater_check_error", "product_failure")
        if isinstance(st, dict) and st.get("phase") == "available" and st.get("latest") == target_spec.desktop_version and any(is_update_btn(n) for n in ax_helper.walk_app_ax_tree(app_pid)):
            break
        time.sleep(1.5)
    else:
        raise GateError("updater_offer_not_discovered", "product_failure")
    install_m = _click_ax(app_pid, "click_update_install", is_update_btn)
    return {"open": open_m, "check": check_m, "install": install_m}


def run_self_update(previous_tag: str, target_tag: str, case_root: Path, dl_dir: Path, *, token: str | None) -> dict[str, Any]:
    plan = plan_self_update(previous_tag, target_tag)
    prev_spec, target_spec = plan["previous"], plan["target"]
    with_ipc = os.environ.get("MACOS_GATE_IPC_CONTINUITY") == "true"
    home, avibe_home, desktop_env = _prepare_env(case_root, seed_workbench=not with_ipc)
    ref = _extract_signed_app(target_spec, dl_dir, case_root / "ref-target", token=token)
    orig = _extract_signed_app(prev_spec, dl_dir, case_root / "Applications", token=token)
    app_dest, status_path, channel_path, owned_pids = orig["app"], home / UPDATE_STATUS_REL, home / UPDATE_CHANNEL_REL, set()
    ipc, extra = None, {}
    try:
        if with_ipc:
            wheel = base.verified_wheel(prev_spec.tag, prev_spec.package_version, dl_dir, token=token)
            desktop_env.update(AVAULT_STORE="file", AVAULT_HOME=str(home / "ipc-vault"))
            ipc = witness.Row(home, desktop_env, prev_spec.package_version)
            ipc.install(wheel)
            ipc.command(ipc.bin / "python", "-IB", REPO_ROOT / "scripts/ipc_row/seed.py", str(PORT))
        proc = _launch_and_hydrate(orig, desktop_env, case_root, owned_pids, "_predecessor")
        ps_before = evaluate_single_runtime(_ps_case(case_root), orig["slot_prefix"], proc.pid)
        owned_pids.update((ps_before["app"], ps_before["service"], ps_before["ui"]))
        sentinel = _create_sentinel(avibe_home, prev_spec.tag)
        if ipc:
            setup_request = partial(_local_request, ipc_setup=True)
            _wait_ipc_dependencies(setup_request)
            ipc.start(ps_before["service"], setup_request)
        click_methods = _trigger_self_update_install(prev_spec, target_spec, plan["check_action"], ps_before["app"], status_path, channel_path)
        deadline, new_pid = time.monotonic() + 360.0, None
        while time.monotonic() < deadline:
            st = _read_json(status_path)
            if isinstance(st, dict) and st.get("phase") == "error":
                raise GateError("updater_install_error", "product_failure")
            plist_ok = _bundle_short_version(app_dest) == target_spec.desktop_version
            apps = [r["pid"] for r in _ps_case(case_root) if r["role"] == "desktop_app" and r["pid"] != ps_before["app"]]
            if apps:
                new_pid = apps[0]
                owned_pids.add(new_pid)
            if plist_ok and (not _is_pid_running(ps_before["app"], proc)) and new_pid is not None:
                code, ready = rc8._probe_ready_status(timeout=2.0)
                ver = intel_smoke.local_json("/api/version")
                if code == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == ref["runtime_id"] and intel_smoke.local_json("/health").get("status") == "ok" and ver.get("managed_by") == "desktop" and ver.get("current") == target_spec.package_version:
                    break
            time.sleep(2.0)
        else:
            raise GateError("self_update_did_not_complete", "product_failure")
        time.sleep(5.0)
        intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_dest), timeout=90)
        updated_sha = base.sha256_file(app_dest / "Contents/MacOS/avibe-desktop")
        if updated_sha != ref["binary_sha256"]:
            raise GateError("updated_binary_sha256_mismatch", "product_failure")
        ps_after = evaluate_single_runtime(_ps_case(case_root), ref["slot_prefix"], new_pid)
        owned_pids.update((ps_after["app"], ps_after["service"], ps_after["ui"]))
        if _is_pid_running(ps_before["app"], proc) or base.pid_alive(ps_before["service"]) or base.pid_alive(ps_before["ui"]):
            raise GateError("old_processes_still_alive_after_self_update", "product_failure")
        if sum(1 for n in rc8._wait_for_workbench_ax(new_pid, timeout=45.0) if n.in_web_area) < rc8.MIN_WORKBENCH_WEB_NODES:
            raise GateError("updated_workbench_not_hydrated", "product_failure")
        cleanup_snap = assert_rollback_cleanup(app_dest, home, expect_rolled_back=False)
        post_status = _read_json(status_path)
        if not isinstance(post_status, dict) or post_status.get("current") != target_spec.desktop_version:
            raise GateError("update_status_current_mismatch", "product_failure", {"expected": target_spec.desktop_version, "actual": post_status.get("current") if isinstance(post_status, dict) else post_status})
        sentinel_ok = _verify_sentinel(avibe_home, sentinel)
        if ipc:
            extra["ipc_continuity"] = {"wheel_sha256": base.sha256_file(wheel), **ipc.finish(ps_after["service"], target_spec.package_version)}
        _kill_quiet(new_pid, 15)
        time.sleep(1.5)
        intel_smoke.stop_bundled_runtime(home, ref["manifest"], desktop_env)
        _wait_zero_case_processes(case_root)
        return {"case": "b_self_update", "previous_tag": prev_spec.tag, "target_tag": target_spec.tag, "check_action": plan["check_action"], "previous_dmg_sha256": orig["dmg_sha256"], "target_dmg_sha256": ref["dmg_sha256"], "updated_binary_sha256": updated_sha, "runtime_id": ref["runtime_id"], "old_pids_all_gone": True, "rollback_cleanup": cleanup_snap, "sentinel_preserved": sentinel_ok, "click_methods": click_methods, "new_runtime_slots": ps_after["slots"], **extra}
    except witness.Failure as exc:
        raise GateError(f"ipc_{exc}", "product_failure") from None
    finally:
        try:
            if ipc:
                ipc.close()
        finally:
            _cleanup_case(case_root, home, [ref["manifest"], orig["manifest"]], desktop_env, owned_pids)


def _write_verdict(evidence_dir: Path, verdict: dict[str, Any]) -> str:
    out = json.dumps(verdict, indent=2, sort_keys=True)
    target = evidence_dir / "verdict.json"
    tmp = evidence_dir / "verdict.json.tmp"
    tmp.write_text(out + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return out


def _assert_wal_missing_or_empty(avibe_home: Path) -> None:
    wal = avibe_home / "state/vibe.sqlite-wal"
    if wal.exists() and wal.stat().st_size > 0:
        raise GateError("refused_db_nonempty_wal_after_read_only_check", "product_failure", {"wal_size": wal.stat().st_size})


def _assert_refused_occupied_state(app_dest: Path, home: Path, target_spec: ReleaseSpec, ref: dict[str, Any], *, stage: str) -> dict[str, Any]:
    if _bundle_short_version(app_dest) != target_spec.desktop_version or base.sha256_file(app_dest / "Contents/MacOS/avibe-desktop") != ref["binary_sha256"]:
        raise GateError("refused_occupied_unexpectedly_swapped_bundle", "product_failure", {"stage": stage})
    rec = _read_json(home / UPDATE_ROLLBACK_REL)
    if not isinstance(rec, dict) or rec.get("state") != "pending_verification" or rec.get("failed_starts") != 1:
        raise GateError("refused_occupied_unexpected_record", "product_failure", {"stage": stage, "record": rec})
    if not (app_dest.parent / ROLLBACK_BACKUP_NAME).exists():
        raise GateError("refused_occupied_backup_unexpectedly_deleted", "product_failure", {"stage": stage})
    if _read_json(home / UPDATE_SKIPPED_REL) == target_spec.desktop_version:
        raise GateError("refused_occupied_unexpectedly_skipped_target", "product_failure", {"stage": stage})
    return rec


def _select_restored_app_pid(
    rows: list[dict[str, Any]],
    pre_update_app_pid: int,
    target_app_pids: set[int],
    *,
    is_pid_running: Callable[[int], bool] = _is_pid_running,
) -> int | None:
    if any(is_pid_running(pid) for pid in target_app_pids):
        return None
    excluded = {pre_update_app_pid, *target_app_pids}
    candidates = [r["pid"] for r in rows if r["role"] == "desktop_app" and r["pid"] not in excluded]
    return candidates[0] if len(candidates) == 1 else None


def _run_rollback_way_back_row(
    row_name: str,
    plan: dict[str, Any],
    ref: dict[str, Any],
    sub_root: Path,
    dl_dir: Path,
    *,
    token: str | None,
    kill_target_service: bool,
    quarantine_mode: str = "unapproved",
) -> dict[str, Any]:
    prev_spec, target_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = _prepare_env(sub_root)
    orig = _extract_signed_app(prev_spec, dl_dir, sub_root / "Applications", token=token, quarantine_mode=quarantine_mode)
    app_dest, status_path, channel_path, owned_pids = orig["app"], home / UPDATE_STATUS_REL, home / UPDATE_CHANNEL_REL, set()
    killed_target_services: set[int] = set()
    target_app_pids: set[int] = set()
    row_result: dict[str, Any] = {}
    try:
        proc = _launch_and_hydrate(orig, desktop_env, sub_root, owned_pids, f"_{row_name}_pre")
        ps_before = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], proc.pid)
        owned_pids.update((ps_before["app"], ps_before["service"], ps_before["ui"]))
        sentinel = _create_sentinel(avibe_home, f"{prev_spec.tag}-{row_name}")
        obstacle_path: str | None = None
        if not kill_target_service:
            obstacle_path = str(plant_runtime_tree_obstacle(home, str(ref["manifest"]["runtime_version"])))
        click_methods = _trigger_self_update_install(prev_spec, target_spec, plan["check_action"], ps_before["app"], status_path, channel_path)
        deadline, restored_pid, saw_target_bundle, rolled_back_seen_at = time.monotonic() + 360.0, None, False, None
        while time.monotonic() < deadline:
            rows = _ps_case(sub_root)
            for row in rows:
                if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                    owned_pids.add(row["pid"])
                if kill_target_service and row["role"] == "runtime_service" and (row["runtime_slot"] or "").startswith(ref["slot_prefix"]) and row["pid"] not in killed_target_services:
                    killed_target_services.add(row["pid"])
                    _kill_quiet(row["pid"], 9)
            ver_now = _bundle_short_version(app_dest)
            if ver_now == target_spec.desktop_version:
                saw_target_bundle = True
                target_app_pids.update(r["pid"] for r in rows if r["role"] == "desktop_app" and r["pid"] != ps_before["app"])
            rec = _read_json(home / UPDATE_ROLLBACK_REL)
            candidate_pid = _select_restored_app_pid(rows, ps_before["app"], target_app_pids)
            rolled_back_on_disk = (
                isinstance(rec, dict)
                and rec.get("state") == "rolled_back"
                and rec.get("from_version") == prev_spec.desktop_version
                and rec.get("to_version") == target_spec.desktop_version
                and rec.get("failed_starts") == 1
                and ver_now == prev_spec.desktop_version
            )
            if rolled_back_on_disk and rolled_back_seen_at is None:
                rolled_back_seen_at = time.monotonic()
            if rolled_back_on_disk and (not _is_pid_running(ps_before["app"], proc)) and candidate_pid is not None:
                code, ready = rc8._probe_ready_status(timeout=2.0)
                ver = intel_smoke.local_json("/api/version")
                if code == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == orig["runtime_id"] and intel_smoke.local_json("/health").get("status") == "ok" and ver.get("managed_by") == "desktop" and ver.get("current") == prev_spec.package_version:
                    restored_pid = candidate_pid
                    break
            if rolled_back_seen_at is not None and candidate_pid is None and (time.monotonic() - rolled_back_seen_at) >= POST_ROLLED_BACK_HANG_SECONDS:
                break
            time.sleep(0.15 if kill_target_service else 1.5)
        if restored_pid is None:
            bundle_ver_fail = _bundle_short_version(app_dest)
            rec_fail = _read_json(home / UPDATE_ROLLBACK_REL)
            diag = _rollback_timeout_diag(sub_root, app_dest, home)
            detail: dict[str, Any] = {
                "quarantine_mode": quarantine_mode,
                "initial_app_quarantine": orig["initial_app_quarantine"],
                "bundle_version": bundle_ver_fail,
                "record": rec_fail,
                "target_app_pids": sorted(target_app_pids),
                "killed_target_services": sorted(killed_target_services),
                "processes": _ps_case(sub_root),
                **diag,
            }
            if kill_target_service and bundle_ver_fail == prev_spec.desktop_version and isinstance(rec_fail, dict) and rec_fail.get("state") == "rolled_back":
                detail["manual_recovery_probe"] = _probe_manual_recovery_after_hang(
                    orig, sub_root, home, avibe_home, desktop_env, sentinel, owned_pids, diag["process_details"]
                )
            raise GateError(f"{row_name}_did_not_roll_back", "product_failure", detail)
        if not saw_target_bundle or not target_app_pids:
            raise GateError(f"{row_name}_target_bundle_never_observed", "product_failure", {"saw_target_bundle": saw_target_bundle, "target_app_pids": sorted(target_app_pids)})
        if kill_target_service and len(killed_target_services) < 2:
            raise GateError(f"{row_name}_expected_two_launched_target_services", "product_failure", {"killed_target_services": sorted(killed_target_services)})
        intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_dest), timeout=90)
        restored_sha = base.sha256_file(app_dest / "Contents/MacOS/avibe-desktop")
        if restored_sha != orig["binary_sha256"]:
            raise GateError(f"{row_name}_restored_binary_sha256_mismatch", "product_failure")
        if _read_json(home / UPDATE_SKIPPED_REL) != target_spec.desktop_version:
            raise GateError(f"{row_name}_target_not_skipped", "product_failure", {"skipped": _read_json(home / UPDATE_SKIPPED_REL)})
        if not bootstrap_log_has_rollback_decision(home, "RolledBack"):
            raise GateError(f"{row_name}_missing_rollback_log_entry", "product_failure")
        cleanup_snap = assert_rollback_cleanup(app_dest, home, expect_rolled_back=True)
        ps_after = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], restored_pid)
        owned_pids.update((ps_after["app"], ps_after["service"], ps_after["ui"]))
        restored_diag = [r for r in _ps_diag(sub_root) if r["pid"] == restored_pid]
        restored_translocated = any(bool(r.get("translocated")) for r in restored_diag)
        if quarantine_mode in {"none", "approved"} and restored_translocated:
            raise GateError(f"{row_name}_restored_app_unexpectedly_translocated", "product_failure", {"restored_diag": restored_diag})
        if kill_target_service and (ps_after["service"] == ps_before["service"] or ps_after["ui"] == ps_before["ui"]):
            raise GateError(f"{row_name}_reused_pre_update_runtime_pids", "product_failure", {"before": ps_before, "after": ps_after})
        if sum(1 for n in rc8._wait_for_workbench_ax(restored_pid, timeout=45.0) if n.in_web_area) < rc8.MIN_WORKBENCH_WEB_NODES:
            raise GateError(f"{row_name}_workbench_not_hydrated", "product_failure")
        sentinel_ok = _verify_sentinel(avibe_home, sentinel)
        row_result.update({
            "row": row_name,
            "quarantine_mode": quarantine_mode,
            "initial_app_quarantine": orig["initial_app_quarantine"],
            "saw_target_bundle": saw_target_bundle,
            "target_app_pids": sorted(target_app_pids),
            "restored_app_pid": restored_pid,
            "restored_app_translocated": restored_translocated,
            "obstacle_path": obstacle_path,
            "killed_target_service_count": len(killed_target_services),
            "service_pid_changed": ps_after["service"] != ps_before["service"],
            "restored_binary_sha256": restored_sha,
            "skipped_version": target_spec.desktop_version,
            "rollback_record": cleanup_snap["record"],
            "backup_deleted": not cleanup_snap["backup_exists"],
            "sentinel_preserved": sentinel_ok,
            "click_methods": click_methods,
            "runtime_slots": ps_after["slots"],
        })
        return row_result
    finally:
        _cleanup_rollback_row(row_name, sub_root, home, [ref["manifest"], orig["manifest"]], desktop_env, owned_pids, row_result)


def _assert_exact_restored_app(
    row_name: str,
    sub_root: Path,
    restored_pid: int,
    excluded: set[int],
    owned_pids: set[int],
) -> list[dict[str, Any]]:
    """Take one authoritative `_ps_diag_snapshot` and enforce that `restored_pid` is
    still alive and is the only restored desktop app in this row."""
    diag = _ps_diag_snapshot(sub_root)
    if diag is None:
        raise GateError(f"{row_name}_ps_snapshot_unavailable", "product_failure", {"sub_root": str(sub_root)})
    for row in diag:
        if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
            owned_pids.add(row["pid"])
    cur_restored = sorted({r["pid"] for r in diag if r["role"] == "desktop_app" and r["pid"] not in excluded})
    if len(cur_restored) > 1 or any(pid != restored_pid for pid in cur_restored):
        raise GateError(
            f"{row_name}_started_twice",
            "product_failure",
            {"expected_restored_pid": restored_pid, "current_restored_pids": cur_restored, "process_details": diag},
        )
    if not base.pid_alive(restored_pid) or restored_pid not in cur_restored:
        raise GateError(
            f"{row_name}_started_and_gone",
            "product_failure",
            {"gone_restored_app_pid": restored_pid, "process_details": diag},
        )
    return diag


def _wait_workbench_hydrated_monitored(
    row_name: str,
    sub_root: Path,
    restored_pid: int,
    excluded: set[int],
    owned_pids: set[int],
    *,
    timeout: float = 45.0,
    slice_seconds: float = 2.0,
) -> None:
    """Wait for Workbench AX hydration while sampling `_ps_diag_snapshot` on every short
    slice so a second launch or app exit during hydration cannot go unseen."""
    deadline = time.monotonic() + timeout
    while True:
        _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids)
        remaining = deadline - time.monotonic()
        slice_timeout = min(slice_seconds, max(0.1, remaining))
        nodes = rc8._wait_for_workbench_ax(restored_pid, timeout=slice_timeout)
        _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids)
        if sum(1 for n in nodes if n.in_web_area) >= rc8.MIN_WORKBENCH_WEB_NODES:
            return
        if time.monotonic() >= deadline:
            raise GateError(f"{row_name}_workbench_not_hydrated", "product_failure")


def _wait_target_exit_within_deadline(
    row_name: str,
    sub_root: Path,
    target_app_pids: set[int],
    excluded: set[int],
    owned_pids: set[int],
    pre_seen_restored: set[int],
    *,
    timeout: float = 30.0,
    poll_interval: float = 0.25,
) -> None:
    """Require evidence that every target app PID has exited at or before `timeout`
    seconds, while collecting any restored desktop PIDs seen during the exit wait."""
    exit_deadline = time.monotonic() + timeout
    while True:
        target_alive = any(base.pid_alive(pid) for pid in target_app_pids)
        checked_at = time.monotonic()
        rows_exit = _ps_diag_snapshot(sub_root)
        if rows_exit is not None:
            for row in rows_exit:
                if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                    owned_pids.add(row["pid"])
            pre_seen_restored.update(
                r["pid"] for r in rows_exit if r["role"] == "desktop_app" and r["pid"] not in excluded
            )
        if not target_alive:
            if checked_at > exit_deadline:
                raise GateError(
                    f"{row_name}_target_exit_within_30s_timeout",
                    "product_failure",
                    {"step": f"{row_name}_target_exit_within_30s", "timeout_seconds": timeout, "process_details": rows_exit or []},
                )
            if rows_exit is not None:
                return
            if time.monotonic() >= exit_deadline:
                raise GateError(
                    f"{row_name}_ps_snapshot_unavailable",
                    "product_failure",
                    {"step": f"{row_name}_target_exit_within_30s", "timeout_seconds": timeout},
                )
            time.sleep(min(poll_interval, max(0.0, exit_deadline - time.monotonic())))
            continue
        now = time.monotonic()
        if now >= exit_deadline:
            raise GateError(
                f"{row_name}_target_exit_within_30s_timeout",
                "product_failure",
                {"step": f"{row_name}_target_exit_within_30s", "timeout_seconds": timeout, "process_details": rows_exit or []},
            )
        time.sleep(min(poll_interval, max(0.0, exit_deadline - now)))


def _observe_unapproved_post_exit(
    row_name: str,
    sub_root: Path,
    orig_app_pid: int,
    target_app_pids: set[int],
    *,
    home: Path | None = None,
    initial_restored_pids: set[int] | None = None,
    observe_seconds: float = HARD_CASE_OBSERVE_SECONDS,
    poll_interval: float = 0.5,
) -> dict[str, Any]:
    """After the old target app exits cleanly, observe for the full `observe_seconds`
    window using one authoritative `_ps_diag_snapshot` per tick (carrying forward any
    restored PIDs already observed after the swap) and classify into two passing
    outcomes or three hard reds:
    - `hard_case_open_held`: `/usr/bin/open` stayed held with either zero restored app
      PIDs OR one held restored PID whose CPU time stayed ~0 and did not grow AND
      which wrote zero lines of its own to `bootstrap.log` after spawn.
    - `started_by_itself_hard_case_not_seen`: exactly one restored app actually ran
      (CPU time grew / exceeded held threshold, wrote a `bootstrap.log` line, or `open`
      returned) and stayed alive.
    - Red (`product_failure`): started twice, started and vanished, or neither started nor held."""
    deadline = time.monotonic() + observe_seconds
    excluded = {orig_app_pid, *target_app_pids}
    open_pids: set[int] = set()
    open_still_running = False
    seen_restored: set[int] = {pid for pid in (initial_restored_pids or set()) if pid not in excluded}
    cur_restored: list[int] = []
    last_diag: list[dict[str, Any]] = []
    saw_valid_snapshot = False
    last_snapshot_valid = False
    restored_sample_count = 0
    valid_cputime_sample_count = 0
    saw_invalid_cputime = False
    first_stat: str | None = None
    last_stat: str | None = None
    first_cputime: str | None = None
    last_cputime: str | None = None
    first_cputime_s: float | None = None
    last_cputime_s: float | None = None
    while True:
        diag = _ps_diag_snapshot(sub_root)
        if diag is not None:
            saw_valid_snapshot = True
            last_snapshot_valid = True
            last_diag = diag
            cur_open = [
                r["pid"]
                for r in diag
                if r["role"] == "other" and r["runtime_slot"] is None and "/usr/bin/open " in r["command"]
            ]
            open_pids.update(cur_open)
            open_still_running = bool(cur_open)
            restored_rows = [r for r in diag if r["role"] == "desktop_app" and r["pid"] not in excluded]
            cur_restored = sorted({r["pid"] for r in restored_rows})
            seen_restored.update(cur_restored)
            if len(cur_restored) > 1 or len(seen_restored) > 1:
                raise GateError(
                    f"{row_name}_started_twice",
                    "product_failure",
                    {
                        "restored_app_pids": sorted(seen_restored),
                        "current_restored_pids": cur_restored,
                        "open_still_running": open_still_running,
                        "open_pids_observed": sorted(open_pids),
                        "process_details": diag,
                    },
                )
            if seen_restored and not cur_restored:
                raise GateError(
                    f"{row_name}_started_and_gone",
                    "product_failure",
                    {
                        "gone_restored_app_pids": sorted(seen_restored),
                        "open_still_running": open_still_running,
                        "open_pids_observed": sorted(open_pids),
                        "process_details": diag,
                    },
                )
            if len(restored_rows) == 1:
                r0 = restored_rows[0]
                restored_sample_count += 1
                st_val = r0.get("stat") if isinstance(r0.get("stat"), str) else None
                ct_val = r0.get("cputime") if isinstance(r0.get("cputime"), str) else None
                ct_s = r0.get("cputime_seconds")
                if ct_s is None and ct_val is not None:
                    ct_s = _parse_ps_cputime_seconds(ct_val)
                if first_stat is None:
                    first_stat = st_val
                last_stat = st_val
                if first_cputime is None:
                    first_cputime = ct_val
                last_cputime = ct_val
                if isinstance(ct_s, (int, float)) and not isinstance(ct_s, bool):
                    valid_cputime_sample_count += 1
                    ct_float = float(ct_s)
                    if first_cputime_s is None:
                        first_cputime_s = ct_float
                    last_cputime_s = ct_float
                else:
                    saw_invalid_cputime = True
                    last_cputime_s = None
        else:
            last_snapshot_valid = False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))
    if not saw_valid_snapshot or not last_snapshot_valid:
        raise GateError(
            f"{row_name}_ps_snapshot_unavailable",
            "product_failure",
            {"observed_seconds": observe_seconds, "open_pids_observed": sorted(open_pids), "process_details": last_diag},
        )
    effective_home = home if home is not None else (sub_root / "h")
    post_spawn_lines = _bootstrap_log_lines_after_spawn(effective_home, sub_root)
    win_snap = _window_snapshot()
    csui_windows = _core_services_ui_agent_windows(win_snap)
    if len(seen_restored) == 1 and len(cur_restored) == 1:
        cputime_grew = (
            saw_invalid_cputime
            or first_cputime_s is None
            or last_cputime_s is None
            or last_cputime_s > first_cputime_s
        )
        enough_valid_samples = (
            valid_cputime_sample_count >= 1
            if observe_seconds <= 0.0
            else valid_cputime_sample_count >= 2
        )
        held_with_process = (
            open_still_running
            and not saw_invalid_cputime
            and enough_valid_samples
            and not cputime_grew
            and last_cputime_s is not None
            and last_cputime_s <= HELD_PROCESS_MAX_CPUTIME_SECONDS
            and post_spawn_lines == []
        )
        base_proof: dict[str, Any] = {
            "observed_seconds": observe_seconds,
            "open_still_running": open_still_running,
            "open_pids_observed": sorted(open_pids),
            "restored_process_sample_count": restored_sample_count,
            "valid_cputime_sample_count": valid_cputime_sample_count,
            "saw_invalid_cputime": saw_invalid_cputime,
            "restored_process_stat_first": first_stat,
            "restored_process_stat_last": last_stat,
            "restored_process_cputime_first": first_cputime,
            "restored_process_cputime_last": last_cputime,
            "cputime_grew": cputime_grew,
            "post_spawn_log_lines": post_spawn_lines,
            "windows": win_snap,
            "core_services_ui_agent_windows": csui_windows,
        }
        if held_with_process:
            return {
                "hard_case_outcome": "hard_case_open_held",
                "hard_case_observed": True,
                "auto_restored_app_detected": False,
                "restored_app_pid": None,
                "held_process_pid": cur_restored[0],
                **base_proof,
            }
        return {
            "hard_case_outcome": "started_by_itself_hard_case_not_seen",
            "hard_case_observed": False,
            "auto_restored_app_detected": True,
            "restored_app_pid": cur_restored[0],
            "held_process_pid": None,
            **base_proof,
        }
    if not seen_restored and open_still_running:
        return {
            "hard_case_outcome": "hard_case_open_held",
            "hard_case_observed": True,
            "observed_seconds": observe_seconds,
            "auto_restored_app_detected": False,
            "restored_app_pid": None,
            "held_process_pid": None,
            "open_still_running": True,
            "open_pids_observed": sorted(open_pids),
            "post_spawn_log_lines": post_spawn_lines,
            "windows": win_snap,
            "core_services_ui_agent_windows": csui_windows,
        }
    raise GateError(
        f"{row_name}_neither_started_nor_held",
        "product_failure",
        {
            "observed_seconds": observe_seconds,
            "open_still_running": open_still_running,
            "open_pids_observed": sorted(open_pids),
            "post_spawn_log_lines": post_spawn_lines,
            "windows": win_snap,
            "core_services_ui_agent_windows": csui_windows,
            "process_details": last_diag,
        },
    )


def _wait_auto_restored_ready(
    row_name: str,
    orig: dict[str, Any],
    prev_spec: ReleaseSpec,
    sub_root: Path,
    app_dest: Path,
    orig_app_pid: int,
    target_app_pids: set[int],
    restored_pid: int,
    owned_pids: set[int],
    *,
    home: Path | None = None,
    timeout: float = 180.0,
    poll_interval: float = 1.0,
) -> dict[str, Any]:
    """Wait until an auto-launched (or Gatekeeper-approved) restored app proves Ready
    with exactly one app, the old version, its own service and no second one, and the
    backup cleared. On timeout, records full diagnostics (bootstrap.log, stat/cputime,
    windows/CoreServicesUIAgent, sample stack, ready/health/version probes, backup)."""
    excluded = {orig_app_pid, *target_app_pids}
    effective_home = home if home is not None else (sub_root / "h")
    deadline = time.monotonic() + timeout
    last_ready_probe: dict[str, Any] = {}
    last_version_probe: dict[str, Any] = {}
    last_health_probe: dict[str, Any] = {}
    while time.monotonic() < deadline:
        _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids)
        code, ready = rc8._probe_ready_status(timeout=2.0)
        last_ready_probe = {"http_status": code, "ready": ready.get("ready"), "desktop_runtime_id": ready.get("desktop_runtime_id")}
        _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids)
        if code == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == orig["runtime_id"]:
            ver = intel_smoke.local_json("/api/version")
            health = intel_smoke.local_json("/health")
            last_version_probe = {"managed_by": ver.get("managed_by"), "current": ver.get("current")}
            last_health_probe = {"status": health.get("status")}
            if (
                health.get("status") == "ok"
                and ver.get("managed_by") == "desktop"
                and ver.get("current") == prev_spec.package_version
                and not (app_dest.parent / ROLLBACK_BACKUP_NAME).exists()
            ):
                break
        time.sleep(poll_interval)
    else:
        if not last_health_probe:
            try:
                health_diag = intel_smoke.local_json("/health")
                last_health_probe = {"status": health_diag.get("status")} if isinstance(health_diag, dict) else {"raw_type": type(health_diag).__name__}
            except Exception as exc:
                last_health_probe = {"error": type(exc).__name__}
        if not last_version_probe:
            try:
                ver_diag = intel_smoke.local_json("/api/version")
                last_version_probe = {"managed_by": ver_diag.get("managed_by"), "current": ver_diag.get("current")} if isinstance(ver_diag, dict) else {"raw_type": type(ver_diag).__name__}
            except Exception as exc:
                last_version_probe = {"error": type(exc).__name__}
        diag = _rollback_timeout_diag(sub_root, app_dest, effective_home)
        raise GateError(
            f"{row_name}_auto_restored_ready_timeout",
            "product_failure",
            {
                "restored_app_pid": restored_pid,
                "backup_exists": (app_dest.parent / ROLLBACK_BACKUP_NAME).exists(),
                "rollback_record": _read_json(effective_home / UPDATE_ROLLBACK_REL),
                "last_ready_probe": last_ready_probe,
                "last_health_probe": last_health_probe,
                "last_version_probe": last_version_probe,
                **diag,
            },
        )
    _wait_workbench_hydrated_monitored(row_name, sub_root, restored_pid, excluded, owned_pids)
    final_diag = _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids)
    return evaluate_single_runtime(final_diag, orig["slot_prefix"], restored_pid)


def _run_rollback_unapproved_exits_cleanly_row(
    plan: dict[str, Any],
    ref: dict[str, Any],
    sub_root: Path,
    dl_dir: Path,
    *,
    token: str | None,
) -> dict[str, Any]:
    """Unapproved `0081` quarantine row (run first on a fresh runner): the old target
    app must always end cleanly within 30 s and leave the signed restored bundle +
    skipped mark on disk. Passes only under two explicit outcomes:
    1. `hard_case_open_held`: `/usr/bin/open` stays held and manual reopen succeeds.
    2. `started_by_itself_hard_case_not_seen`: macOS starts exactly one restored app
       by itself, which proves Ready (old version, single service, backup cleared,
       sentinel intact) and records `hard case: NOT SEEN`."""
    row_name = "way_back_unapproved_exits_cleanly"
    prev_spec, target_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = _prepare_env(sub_root)
    orig = _extract_signed_app(prev_spec, dl_dir, sub_root / "Applications", token=token, quarantine_mode="unapproved")
    app_dest, status_path, channel_path, owned_pids = orig["app"], home / UPDATE_STATUS_REL, home / UPDATE_CHANNEL_REL, set()
    target_app_pids: set[int] = set()
    pre_seen_restored: set[int] = set()
    row_result: dict[str, Any] = {}
    try:
        proc = _launch_and_hydrate(orig, desktop_env, sub_root, owned_pids, f"_{row_name}_pre")
        ps_before = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], proc.pid)
        owned_pids.update((ps_before["app"], ps_before["service"], ps_before["ui"]))
        sentinel = _create_sentinel(avibe_home, f"{prev_spec.tag}-{row_name}")
        obstacle_path = str(plant_runtime_tree_obstacle(home, str(ref["manifest"]["runtime_version"])))
        click_methods = _trigger_self_update_install(prev_spec, target_spec, plan["check_action"], ps_before["app"], status_path, channel_path)
        deadline, saw_target_bundle, swapped_logged = time.monotonic() + 240.0, False, False
        while time.monotonic() < deadline:
            rows = _ps_diag_snapshot(sub_root)
            if rows is not None:
                for row in rows:
                    if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                        owned_pids.add(row["pid"])
            ver_now = _bundle_short_version(app_dest)
            if rows is not None and ver_now == target_spec.desktop_version:
                saw_target_bundle = True
                target_app_pids.update(r["pid"] for r in rows if r["role"] == "desktop_app" and r["pid"] != ps_before["app"])
            elif rows is not None and saw_target_bundle and ver_now == prev_spec.desktop_version:
                excluded_now = {ps_before["app"], *target_app_pids}
                pre_seen_restored.update(r["pid"] for r in rows if r["role"] == "desktop_app" and r["pid"] not in excluded_now)
            rec = _read_json(home / UPDATE_ROLLBACK_REL)
            if (
                isinstance(rec, dict)
                and rec.get("state") == "rolled_back"
                and ver_now == prev_spec.desktop_version
                and bootstrap_log_has_rollback_decision(home, "RolledBack")
                and bootstrap_log_has_event(home, "update.restart", 'outcome="spawned"')
            ):
                swapped_logged = True
                break
            time.sleep(1.0)
        if not swapped_logged:
            diag = _rollback_timeout_diag(sub_root, app_dest, home)
            raise GateError(
                f"{row_name}_rollback_did_not_spawn_restart",
                "product_failure",
                {"bundle_version": _bundle_short_version(app_dest), "record": _read_json(home / UPDATE_ROLLBACK_REL), "target_app_pids": sorted(target_app_pids), **diag},
            )
        if not saw_target_bundle or not target_app_pids:
            raise GateError(f"{row_name}_target_bundle_never_observed", "product_failure", {"saw_target_bundle": saw_target_bundle, "target_app_pids": sorted(target_app_pids)})
        excluded = {ps_before["app"], *target_app_pids}
        _wait_target_exit_within_deadline(row_name, sub_root, target_app_pids, excluded, owned_pids, pre_seen_restored)
        hard_case_proof = _observe_unapproved_post_exit(
            row_name,
            sub_root,
            ps_before["app"],
            target_app_pids,
            home=home,
            initial_restored_pids=pre_seen_restored,
        )
        intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_dest), timeout=90)
        if _bundle_short_version(app_dest) != prev_spec.desktop_version:
            raise GateError(f"{row_name}_restored_bundle_version_mismatch", "product_failure", {"bundle_version": _bundle_short_version(app_dest)})
        if base.sha256_file(app_dest / "Contents/MacOS/avibe-desktop") != orig["binary_sha256"]:
            raise GateError(f"{row_name}_restored_binary_sha256_mismatch", "product_failure")
        if _read_json(home / UPDATE_SKIPPED_REL) != target_spec.desktop_version:
            raise GateError(f"{row_name}_target_not_skipped", "product_failure", {"skipped": _read_json(home / UPDATE_SKIPPED_REL)})
        outcome = str(hard_case_proof["hard_case_outcome"])
        held_pid = hard_case_proof.get("held_process_pid")
        gatekeeper_click: str | None = None
        if outcome == "hard_case_open_held" and held_pid is not None:
            gatekeeper_click = _click_gatekeeper_open_dialog()
            if not gatekeeper_click.startswith("clicked_"):
                raise GateError(
                    f"{row_name}_gatekeeper_open_click_failed",
                    "product_failure",
                    {"click_result": gatekeeper_click, "hard_case_proof": hard_case_proof, **_rollback_timeout_diag(sub_root, app_dest, home)},
                )
            restored_pid = int(held_pid)
            owned_pids.add(restored_pid)
            reopened_via = f"gatekeeper_click:{gatekeeper_click}"
            _wait_auto_restored_ready(
                row_name, orig, prev_spec, sub_root, app_dest, ps_before["app"], target_app_pids, restored_pid, owned_pids, home=home
            )
        elif outcome == "hard_case_open_held":
            reopened = _launch_and_hydrate(
                orig,
                desktop_env,
                sub_root,
                owned_pids,
                f"_{row_name}_reopen",
                on_poll=lambda pid: _assert_exact_restored_app(row_name, sub_root, pid, excluded, owned_pids),
                wait_ax=lambda pid: _wait_workbench_hydrated_monitored(row_name, sub_root, pid, excluded, owned_pids),
            )
            restored_pid = reopened.pid
            reopened_via = "program file"
            _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids)
        else:
            restored_pid = int(hard_case_proof["restored_app_pid"])
            owned_pids.add(restored_pid)
            reopened_via = "started_by_itself"
            _wait_auto_restored_ready(
                row_name, orig, prev_spec, sub_root, app_dest, ps_before["app"], target_app_pids, restored_pid, owned_pids, home=home
            )
        cleanup_snap = assert_rollback_cleanup(
            app_dest,
            home,
            expect_rolled_back=True,
            on_poll=lambda: _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids),
        )
        sentinel_ok = _verify_sentinel(avibe_home, sentinel)
        final_diag = _assert_exact_restored_app(row_name, sub_root, restored_pid, excluded, owned_pids)
        ps_after = evaluate_single_runtime(final_diag, orig["slot_prefix"], restored_pid)
        owned_pids.update((ps_after["app"], ps_after["service"], ps_after["ui"]))
        row_result.update({
            "row": row_name,
            "quarantine_mode": "unapproved",
            "initial_app_quarantine": orig["initial_app_quarantine"],
            "obstacle_path": obstacle_path,
            "target_app_pids": sorted(target_app_pids),
            "hard_case_outcome": outcome,
            "hard_case_observed": outcome == "hard_case_open_held",
            "hard_case_proof": hard_case_proof,
            "reopened_via": reopened_via,
            "reopened_app_pid": restored_pid,
            "skipped_version": target_spec.desktop_version,
            "rollback_record": cleanup_snap["record"],
            "backup_deleted": not cleanup_snap["backup_exists"],
            "sentinel_preserved": sentinel_ok,
            "click_methods": click_methods,
            "runtime_slots": ps_after["slots"],
        })
        return row_result
    finally:
        _cleanup_rollback_row(row_name, sub_root, home, [ref["manifest"], orig["manifest"]], desktop_env, owned_pids, row_result)


def _run_rollback_refused_db_row(
    plan: dict[str, Any],
    ref: dict[str, Any],
    sub_root: Path,
    dl_dir: Path,
    *,
    token: str | None,
) -> dict[str, Any]:
    prev_spec, target_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = _prepare_env(sub_root)
    orig = _extract_signed_app(prev_spec, dl_dir, sub_root / "Applications", token=token)
    app_dest, status_path, channel_path, owned_pids = orig["app"], home / UPDATE_STATUS_REL, home / UPDATE_CHANNEL_REL, set()
    row_result: dict[str, Any] = {}
    try:
        proc = _launch_and_hydrate(orig, desktop_env, sub_root, owned_pids, "_refused_db_pre")
        ps_before = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], proc.pid)
        owned_pids.update((ps_before["app"], ps_before["service"], ps_before["ui"]))
        _create_sentinel(avibe_home, f"{prev_spec.tag}-refused-db")
        obstacle_path = str(plant_runtime_tree_obstacle(home, str(ref["manifest"]["runtime_version"])))
        click_methods = _trigger_self_update_install(prev_spec, target_spec, plan["check_action"], ps_before["app"], status_path, channel_path)
        wait_fail1 = time.monotonic() + 240.0
        while time.monotonic() < wait_fail1:
            for row in _ps_case(sub_root):
                if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                    owned_pids.add(row["pid"])
            rec = _read_json(home / UPDATE_ROLLBACK_REL)
            if isinstance(rec, dict) and rec.get("state") == "pending_verification" and rec.get("failed_starts") == 1 and _bundle_short_version(app_dest) == target_spec.desktop_version and not _is_pid_running(ps_before["app"], proc):
                break
            time.sleep(0.5)
        else:
            raise GateError("refused_db_first_failure_not_observed", "product_failure", {"record": _read_json(home / UPDATE_ROLLBACK_REL), "bundle_version": _bundle_short_version(app_dest)})
        intel_smoke.stop_bundled_runtime(home, orig["manifest"], desktop_env)
        _wait_step(lambda: not base.pid_alive(ps_before["service"]), 15, "refused_db_stop_orig_service", sub_root)
        db_sha_before = stamp_incompatible_database(avibe_home)
        wait_refuse = time.monotonic() + 180.0
        while time.monotonic() < wait_refuse:
            for row in _ps_case(sub_root):
                if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                    owned_pids.add(row["pid"])
            rec = _read_json(home / UPDATE_ROLLBACK_REL)
            if isinstance(rec, dict) and rec.get("state") == "refused_database_incompatible":
                break
            time.sleep(1.0)
        else:
            raise GateError("refused_db_state_not_recorded", "product_failure", {"record": _read_json(home / UPDATE_ROLLBACK_REL), "bundle_version": _bundle_short_version(app_dest)})
        if _bundle_short_version(app_dest) != target_spec.desktop_version or base.sha256_file(app_dest / "Contents/MacOS/avibe-desktop") != ref["binary_sha256"]:
            raise GateError("refused_db_unexpectedly_swapped_bundle", "product_failure")
        if not (app_dest.parent / ROLLBACK_BACKUP_NAME).exists():
            raise GateError("refused_db_backup_unexpectedly_deleted", "product_failure")
        if _read_json(home / UPDATE_SKIPPED_REL) == target_spec.desktop_version:
            raise GateError("refused_db_unexpectedly_skipped_target", "product_failure")
        if not bootstrap_log_has_rollback_decision(home, "RefusedDatabaseIncompatible"):
            raise GateError("refused_db_missing_log_entry", "product_failure")
        db_sha_after = base.sha256_file(avibe_home / "state/vibe.sqlite")
        if db_sha_after != db_sha_before:
            raise GateError("refused_db_modified_sqlite_during_read_only_check", "product_failure")
        _assert_wal_missing_or_empty(avibe_home)
        row_result.update({
            "row": "refused_database_incompatible",
            "obstacle_path": obstacle_path,
            "rollback_record": _read_json(home / UPDATE_ROLLBACK_REL),
            "stayed_on_target_version": target_spec.desktop_version,
            "db_unchanged_sha256": db_sha_after,
            "wal_missing_or_empty": True,
            "target_not_skipped": True,
            "click_methods": click_methods,
        })
        return row_result
    finally:
        _cleanup_rollback_row("refused_db", sub_root, home, [ref["manifest"], orig["manifest"]], desktop_env, owned_pids, row_result)


def _run_rollback_refused_occupied_row(
    plan: dict[str, Any],
    ref: dict[str, Any],
    sub_root: Path,
    dl_dir: Path,
    *,
    token: str | None,
) -> dict[str, Any]:
    prev_spec, target_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = _prepare_env(sub_root)
    orig = _extract_signed_app(prev_spec, dl_dir, sub_root / "Applications", token=token)
    app_dest, status_path, channel_path, owned_pids = orig["app"], home / UPDATE_STATUS_REL, home / UPDATE_CHANNEL_REL, set()
    row_result: dict[str, Any] = {}
    try:
        proc = _launch_and_hydrate(orig, desktop_env, sub_root, owned_pids, "_refused_occ_pre")
        ps_before = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], proc.pid)
        owned_pids.update((ps_before["app"], ps_before["service"], ps_before["ui"]))
        _create_sentinel(avibe_home, f"{prev_spec.tag}-refused-occ")
        with _DummyNonAvibeServer() as dummy:
            set_config_setup_port(avibe_home, dummy.port)
            click_methods = _trigger_self_update_install(prev_spec, target_spec, plan["check_action"], ps_before["app"], status_path, channel_path)
            decision_wait_started = time.monotonic()
            deadline = decision_wait_started + ROLLBACK_REFUSED_OCCUPIED_WAIT_SECONDS
            decision_seconds: float | None = None
            while time.monotonic() < deadline:
                for row in _ps_case(sub_root):
                    if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                        owned_pids.add(row["pid"])
                if bootstrap_log_has_rollback_decision(home, "RefusedOccupied"):
                    decision_seconds = round(time.monotonic() - decision_wait_started, 2)
                    break
                time.sleep(1.5)
            else:
                raise GateError(
                    "refused_occupied_decision_not_logged",
                    "product_failure",
                    {
                        "decision_wait_seconds": round(time.monotonic() - decision_wait_started, 2),
                        "wait_timeout_seconds": ROLLBACK_REFUSED_OCCUPIED_WAIT_SECONDS,
                        "record": _read_json(home / UPDATE_ROLLBACK_REL),
                        "bundle_version": _bundle_short_version(app_dest),
                        "processes": _ps_case(sub_root),
                        "bootstrap_log_tail": _bootstrap_log_tail(home, sub_root, 40),
                    },
                )
            _assert_refused_occupied_state(app_dest, home, target_spec, ref, stage="initial")
            time.sleep(10.0)
            rec = _assert_refused_occupied_state(app_dest, home, target_spec, ref, stage="after_10s")
            row_result.update({
                "row": "refused_port_occupied",
                "occupied_port": dummy.port,
                "decision_seconds": decision_seconds,
                "rollback_record": rec,
                "stayed_on_target_version": target_spec.desktop_version,
                "logged_refused_occupied": True,
                "rechecked_after_seconds": 10,
                "target_not_skipped": True,
                "click_methods": click_methods,
            })
            return row_result
    finally:
        _cleanup_rollback_row("refused_occ", sub_root, home, [ref["manifest"], orig["manifest"]], desktop_env, owned_pids, row_result)


def _run_rollback_quit_during_wait_row(
    plan: dict[str, Any],
    ref: dict[str, Any],
    sub_root: Path,
    dl_dir: Path,
    *,
    token: str | None,
) -> dict[str, Any]:
    prev_spec, target_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = _prepare_env(sub_root)
    orig = _extract_signed_app(prev_spec, dl_dir, sub_root / "Applications", token=token, quarantine_mode="approved")
    app_dest, status_path, channel_path, owned_pids = orig["app"], home / UPDATE_STATUS_REL, home / UPDATE_CHANNEL_REL, set()
    target_app_pids: set[int] = set()
    row_result: dict[str, Any] = {}
    try:
        proc = _launch_and_hydrate(orig, desktop_env, sub_root, owned_pids, "_quit_wait_pre")
        ps_before = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], proc.pid)
        owned_pids.update((ps_before["app"], ps_before["service"], ps_before["ui"]))
        sentinel = _create_sentinel(avibe_home, f"{prev_spec.tag}-quit-wait")
        obstacle_path = str(plant_runtime_tree_obstacle(home, str(ref["manifest"]["runtime_version"])))
        click_methods = _trigger_self_update_install(prev_spec, target_spec, plan["check_action"], ps_before["app"], status_path, channel_path)
        wait_fail1, target_pid = time.monotonic() + 240.0, None
        while time.monotonic() < wait_fail1:
            rows = _ps_case(sub_root)
            for row in rows:
                if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                    owned_pids.add(row["pid"])
            rec = _read_json(home / UPDATE_ROLLBACK_REL)
            apps = [r["pid"] for r in rows if r["role"] == "desktop_app" and r["pid"] != ps_before["app"]]
            if isinstance(rec, dict) and rec.get("state") == "pending_verification" and rec.get("failed_starts") == 1 and _bundle_short_version(app_dest) == target_spec.desktop_version and not _is_pid_running(ps_before["app"], proc) and len(apps) == 1:
                target_pid = apps[0]
                target_app_pids.add(target_pid)
                break
            time.sleep(0.5)
        else:
            raise GateError("quit_wait_first_failure_not_observed", "product_failure", {"record": _read_json(home / UPDATE_ROLLBACK_REL), "bundle_version": _bundle_short_version(app_dest), "processes": _ps_case(sub_root)})
        # Let B finish transitioning from handle_launch_failure into the 30 s wait state.
        time.sleep(1.0)
        quit_method = _quit_via_dialog(target_pid, "Keep Runtime running", "quit_during_30s_wait", sub_root)
        time.sleep(5.0)
        if _is_pid_running(target_pid) or any(r["role"] == "desktop_app" for r in _ps_case(sub_root)):
            raise GateError("quit_wait_app_still_running", "product_failure", {"pid": target_pid, "processes": _ps_case(sub_root)})
        rec_after_quit = _read_json(home / UPDATE_ROLLBACK_REL)
        if _bundle_short_version(app_dest) != target_spec.desktop_version or not isinstance(rec_after_quit, dict) or rec_after_quit.get("state") != "pending_verification" or rec_after_quit.get("failed_starts") != 1:
            raise GateError("quit_wait_unexpected_state_after_quit", "product_failure", {"bundle_version": _bundle_short_version(app_dest), "record": rec_after_quit})
        if _read_json(home / UPDATE_SKIPPED_REL) == target_spec.desktop_version:
            raise GateError("quit_wait_skipped_before_second_start", "product_failure")
        relaunch_proc = subprocess.Popen([str(app_dest / "Contents/MacOS/avibe-desktop")], cwd=sub_root, env=desktop_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        owned_pids.add(relaunch_proc.pid)
        target_app_pids.add(relaunch_proc.pid)
        deadline, restored_pid = time.monotonic() + 240.0, None
        while time.monotonic() < deadline:
            rows = _ps_case(sub_root)
            for row in rows:
                if row["role"] in {"desktop_app", "runtime_service", "runtime_ui"}:
                    owned_pids.add(row["pid"])
            ver_now = _bundle_short_version(app_dest)
            if ver_now == target_spec.desktop_version:
                target_app_pids.update(r["pid"] for r in rows if r["role"] == "desktop_app" and r["pid"] != ps_before["app"])
            rec = _read_json(home / UPDATE_ROLLBACK_REL)
            candidate_pid = _select_restored_app_pid(
                rows,
                ps_before["app"],
                target_app_pids,
                is_pid_running=lambda pid: _is_pid_running(pid, relaunch_proc if pid == relaunch_proc.pid else None),
            )
            if (
                isinstance(rec, dict)
                and rec.get("state") == "rolled_back"
                and rec.get("from_version") == prev_spec.desktop_version
                and rec.get("to_version") == target_spec.desktop_version
                and rec.get("failed_starts") == 1
                and ver_now == prev_spec.desktop_version
                and (not _is_pid_running(ps_before["app"], proc))
                and candidate_pid is not None
            ):
                code, ready = rc8._probe_ready_status(timeout=2.0)
                ver = intel_smoke.local_json("/api/version")
                if code == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == orig["runtime_id"] and intel_smoke.local_json("/health").get("status") == "ok" and ver.get("managed_by") == "desktop" and ver.get("current") == prev_spec.package_version:
                    restored_pid = candidate_pid
                    break
            time.sleep(1.5)
        else:
            diag = _rollback_timeout_diag(sub_root, app_dest, home)
            raise GateError("quit_wait_next_start_did_not_roll_back", "product_failure", {"bundle_version": _bundle_short_version(app_dest), "record": _read_json(home / UPDATE_ROLLBACK_REL), "target_app_pids": sorted(target_app_pids), "processes": _ps_case(sub_root), **diag})
        intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_dest), timeout=90)
        restored_sha = base.sha256_file(app_dest / "Contents/MacOS/avibe-desktop")
        if restored_sha != orig["binary_sha256"]:
            raise GateError("quit_wait_restored_binary_sha256_mismatch", "product_failure")
        if _read_json(home / UPDATE_SKIPPED_REL) != target_spec.desktop_version:
            raise GateError("quit_wait_target_not_skipped", "product_failure", {"skipped": _read_json(home / UPDATE_SKIPPED_REL)})
        if not bootstrap_log_has_rollback_decision(home, "RolledBack"):
            raise GateError("quit_wait_missing_rollback_log_entry", "product_failure")
        cleanup_snap = assert_rollback_cleanup(app_dest, home, expect_rolled_back=True)
        ps_after = evaluate_single_runtime(_ps_case(sub_root), orig["slot_prefix"], restored_pid)
        owned_pids.update((ps_after["app"], ps_after["service"], ps_after["ui"]))
        if sum(1 for n in rc8._wait_for_workbench_ax(restored_pid, timeout=45.0) if n.in_web_area) < rc8.MIN_WORKBENCH_WEB_NODES:
            raise GateError("quit_wait_workbench_not_hydrated", "product_failure")
        sentinel_ok = _verify_sentinel(avibe_home, sentinel)
        row_result.update({
            "row": "quit_during_30s_wait",
            "obstacle_path": obstacle_path,
            "quit_method": quit_method,
            "target_app_pids": sorted(target_app_pids),
            "restored_app_pid": restored_pid,
            "restored_binary_sha256": restored_sha,
            "skipped_version": target_spec.desktop_version,
            "rollback_record": cleanup_snap["record"],
            "backup_deleted": not cleanup_snap["backup_exists"],
            "sentinel_preserved": sentinel_ok,
            "click_methods": click_methods,
            "runtime_slots": ps_after["slots"],
        })
        return row_result
    finally:
        _cleanup_rollback_row("quit_wait", sub_root, home, [ref["manifest"], orig["manifest"]], desktop_env, owned_pids, row_result)


def _rollback_scope_metadata(rollback_row: str) -> dict[str, Any]:
    all_names = [
        "way_back_unapproved_exits_cleanly",
        "way_back_complete_no_quarantine",
        "way_back_complete_approved",
        "way_back_launched_service_stopped",
        "refused_database_incompatible",
        "refused_port_occupied",
        "quit_during_30s_wait",
    ]
    if rollback_row == "all":
        return {}
    return {
        "selected_row": rollback_row,
        "omitted_rows": [name for name in all_names if name != rollback_row],
    }


def run_rollback(
    previous_tag: str,
    target_tag: str,
    case_root: Path,
    dl_dir: Path,
    *,
    token: str | None,
    rollback_row: str = "all",
    on_row_done: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if rollback_row not in ALLOWED_ROLLBACK_ROWS:
        raise GateError("invalid_rollback_row", "input_error", {"rollback_row": rollback_row})
    scope_meta = _rollback_scope_metadata(rollback_row)
    rows: dict[str, dict[str, Any]] = {}
    summary: dict[str, Any] = {
        "case": "c_rollback",
        **scope_meta,
        "rows": rows,
    }
    if scope_meta and on_row_done is not None:
        on_row_done(summary)
    plan = plan_self_update(previous_tag, target_tag)
    prev_spec, target_spec = plan["previous"], plan["target"]
    summary["previous_tag"] = prev_spec.tag
    summary["target_tag"] = target_spec.tag
    summary["check_action"] = plan["check_action"]
    if scope_meta and on_row_done is not None:
        on_row_done(summary)
    ref = _extract_signed_app(target_spec, dl_dir, case_root / "ref-target", token=token)
    summary["target_dmg_sha256"] = ref["dmg_sha256"]
    # Run the unapproved-quarantine row first on the fresh runner before approved
    # rows teach LaunchServices/syspolicyd about the previous signed CDHash.
    all_specs: list[tuple[str, Path, Callable[[], dict[str, Any]]]] = [
        ("way_back_unapproved_exits_cleanly", case_root / "row-way-back-unapproved", lambda: _run_rollback_unapproved_exits_cleanly_row(plan, ref, case_root / "row-way-back-unapproved", dl_dir, token=token)),
        ("way_back_complete_no_quarantine", case_root / "row-way-back-none", lambda: _run_rollback_way_back_row("way_back_complete_no_quarantine", plan, ref, case_root / "row-way-back-none", dl_dir, token=token, kill_target_service=False, quarantine_mode="none")),
        ("way_back_complete_approved", case_root / "row-way-back-approved", lambda: _run_rollback_way_back_row("way_back_complete_approved", plan, ref, case_root / "row-way-back-approved", dl_dir, token=token, kill_target_service=False, quarantine_mode="approved")),
        ("way_back_launched_service_stopped", case_root / "row-launched-stop", lambda: _run_rollback_way_back_row("way_back_launched_service_stopped", plan, ref, case_root / "row-launched-stop", dl_dir, token=token, kill_target_service=True, quarantine_mode="none")),
    ]
    if ROLLBACK_DIAGNOSTIC_ONLY_WAY_BACK:
        summary["diagnostic_only_way_back"] = True
        if rollback_row == "all":
            summary["omitted_rows"] = ["refused_database_incompatible", "refused_port_occupied", "quit_during_30s_wait"]
    else:
        all_specs.extend([
            ("refused_database_incompatible", case_root / "row-refused-db", lambda: _run_rollback_refused_db_row(plan, ref, case_root / "row-refused-db", dl_dir, token=token)),
            ("refused_port_occupied", case_root / "row-refused-occupied", lambda: _run_rollback_refused_occupied_row(plan, ref, case_root / "row-refused-occupied", dl_dir, token=token)),
            ("quit_during_30s_wait", case_root / "row-quit-wait", lambda: _run_rollback_quit_during_wait_row(plan, ref, case_root / "row-quit-wait", dl_dir, token=token)),
        ])
    row_specs = [spec for spec in all_specs if spec[0] == rollback_row] if rollback_row != "all" else all_specs
    failed_rows: list[str] = []
    failed_cleanups: list[str] = []
    for idx, (name, row_sub_root, fn) in enumerate(row_specs):
        row_started = time.monotonic()
        abort_after_row = False
        cleanup: RowCleanupError | None = None
        try:
            try:
                row_res = fn()
            except RowCleanupError as err:
                cleanup = err
                if not err.row_result:
                    raise (err.row_error or err)
                row_res = err.row_result
            rows[name] = {"status": "pass", "elapsed_seconds": round(time.monotonic() - row_started, 2), "result": row_res}
            if name == "way_back_unapproved_exits_cleanly" and isinstance(row_res.get("hard_case_outcome"), str):
                outcome = str(row_res["hard_case_outcome"])
                observed = outcome == "hard_case_open_held"
                summary["hard_case_outcome"] = outcome
                summary["hard_case_observed"] = observed
                summary["hard_case_summary"] = "hard case: SEEN (open held)" if observed else "hard case: NOT SEEN"
        except GateError as err:
            failed_rows.append(name)
            rows[name] = {
                "status": "fail",
                "elapsed_seconds": round(time.monotonic() - row_started, 2),
                "classification": err.classification,
                "error_code": err.code,
                "error_detail": _attach_bootstrap_log_tail(err.detail, row_sub_root),
            }
            if err.code.endswith("_open_cleanup_timeout") or _lingering_row_open_pids(row_sub_root, set()) != []:
                abort_after_row = True
        except Exception as exc:
            failed_rows.append(name)
            rows[name] = {
                "status": "fail",
                "elapsed_seconds": round(time.monotonic() - row_started, 2),
                "classification": "unexpected_error",
                "error_code": type(exc).__name__,
                "error_detail": _attach_bootstrap_log_tail({"type": type(exc).__name__, "message": str(exc)[:400]}, row_sub_root),
            }
            if _lingering_row_open_pids(row_sub_root, set()) != []:
                abort_after_row = True
        if cleanup is not None:
            failed_cleanups.append(name)
            rows[name]["cleanup"] = {
                "status": "fail",
                "classification": cleanup.classification,
                "error_code": cleanup.code,
                "error_detail": _attach_bootstrap_log_tail(cleanup.detail, row_sub_root),
            }
            # The next rows would only find the port taken: they are named as not run.
            abort_after_row = True
        if abort_after_row and idx + 1 < len(row_specs):
            summary["aborted_remaining_rows"] = [rem_name for rem_name, _, _ in row_specs[idx + 1 :]]
        if on_row_done is not None:
            on_row_done(summary)
        if abort_after_row:
            break
    if failed_rows or failed_cleanups:
        failed_classes = {rows[n].get("classification") for n in failed_rows} | {rows[n]["cleanup"]["classification"] for n in failed_cleanups}
        top_class = "arrangement_failure" if failed_classes == {"arrangement_failure"} else "product_failure"
        detail = {"failed_rows": failed_rows, **({"failed_cleanups": failed_cleanups} if failed_cleanups else {})}
        raise GateError("rollback_rows_failed" if failed_rows else "rollback_cleanup_failed", top_class, detail)
    return summary


def _gate_last_line(verdict: dict[str, Any]) -> str | None:
    if verdict.get("case") != "rollback":
        return None
    result = verdict.get("result")
    if not isinstance(result, dict):
        return None
    status = verdict.get("status", "fail")
    hc = result.get("hard_case_summary")
    omitted = result.get("omitted_rows")
    selected = result.get("selected_row")
    scoped = isinstance(selected, str) and isinstance(omitted, list) and bool(omitted)
    scope_text = f"single row only: {selected}; {len(omitted)} rows omitted" if scoped else ""
    if isinstance(hc, str) and hc:
        suffix = f" ({scope_text})" if scoped else ""
        return f"rollback gate {status}: {hc}{suffix}"
    if scoped:
        err_code = verdict.get("error_code")
        err_part = f" ({err_code})" if isinstance(err_code, str) and err_code else ""
        return f"rollback gate {status}{err_part}: {scope_text}"
    return None


def main() -> int:
    gh_tok, gh_tok2 = os.environ.pop("GITHUB_TOKEN", None), os.environ.pop("GH_TOKEN", None)
    token = gh_tok or gh_tok2
    parser = argparse.ArgumentParser(description="Hosted macOS signed-Desktop standing gate")
    parser.add_argument("--case", required=True, choices=["relaunch", "self_update", "rollback"])
    parser.add_argument("--evidence-dir", required=True)
    args = parser.parse_args()
    if any(os.environ.get(k) != v for k, v in (("GITHUB_ACTIONS", "true"), ("RUNNER_ENVIRONMENT", "github-hosted"), ("GITHUB_REPOSITORY", intel_smoke.REPO), ("GITHUB_EVENT_NAME", "workflow_dispatch"), ("GITHUB_REF", "refs/heads/master"))) or platform.system() != "Darwin" or platform.machine() != "arm64":
        return 2
    evidence_dir, runner_temp = Path(args.evidence_dir).resolve(), Path(os.environ["RUNNER_TEMP"]).resolve()
    case_root, dl_dir = runner_temp / f"macos-gate-{args.case}", runner_temp / "macos-gate-downloads"
    shutil.rmtree(case_root, ignore_errors=True)
    for d in (evidence_dir, case_root, dl_dir):
        d.mkdir(parents=True, exist_ok=True)
    started, rc = time.monotonic(), 1
    verdict: dict[str, Any] = {"schema_version": 1, "case": args.case, "run_id": os.environ.get("GITHUB_RUN_ID"), "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"), "status": "fail", "classification": None, "error_code": None, "error_detail": None, "result": None}
    try:
        target_tag = os.environ.get("MACOS_GATE_TARGET_TAG", "").strip()
        previous_tag = os.environ.get("MACOS_GATE_PREVIOUS_TAG", "").strip()
        if args.case == "relaunch":
            verdict["result"] = run_relaunch(target_tag, case_root, dl_dir, token=token)
        elif args.case == "self_update":
            verdict["result"] = run_self_update(previous_tag, target_tag, case_root, dl_dir, token=token)
        else:
            def _flush_row(partial: dict[str, Any]) -> None:
                verdict["status"] = "in_progress"
                verdict["result"] = partial
                verdict["elapsed_seconds"] = round(time.monotonic() - started, 2)
                _write_verdict(evidence_dir, verdict)

            rollback_row = os.environ.get("MACOS_GATE_ROLLBACK_ROW", "all").strip() or "all"
            verdict["result"] = run_rollback(
                previous_tag,
                target_tag,
                case_root,
                dl_dir,
                token=token,
                rollback_row=rollback_row,
                on_row_done=_flush_row,
            )
        verdict["status"], rc = "pass", 0
    except GateError as err:
        verdict["status"], verdict["classification"], verdict["error_code"], verdict["error_detail"] = (
            "fail",
            err.classification,
            err.code,
            _attach_bootstrap_log_tail(err.detail, case_root),
        )
    except Exception as exc:
        verdict["status"], verdict["classification"], verdict["error_code"] = "fail", "unexpected_error", type(exc).__name__
        verdict["error_detail"] = _attach_bootstrap_log_tail({"type": type(exc).__name__, "message": str(exc)[:400]}, case_root)
    finally:
        verdict["elapsed_seconds"] = round(time.monotonic() - started, 2)
        print(_write_verdict(evidence_dir, verdict))
        last_line = _gate_last_line(verdict)
        if last_line:
            print(last_line)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
