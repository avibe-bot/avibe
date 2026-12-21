"""Case D rehearsal: CLI restart, upgrade, and 90s service gap with Desktop open."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import threading
import time
from typing import Any

try:
    from scripts import macos_ax_helper as ax_helper
    from scripts import smoke_desktop_first_open_attach as base
    from scripts import smoke_published_intel_desktop as intel_smoke
except ImportError:  # pragma: no cover - direct invocation from scripts/
    import macos_ax_helper as ax_helper  # type: ignore[no-redef]
    import smoke_desktop_first_open_attach as base  # type: ignore[no-redef]
    import smoke_published_intel_desktop as intel_smoke  # type: ignore[no-redef]

APP_SUPPORT_REL = Path("Library/Application Support/bot.avibe.desktop")
PRIVATE_RUNTIME_REL = APP_SUPPORT_REL / "runtime/trees.noindex"
AUTO_UPDATE_REL = APP_SUPPORT_REL / "update-auto.json"
UPDATE_STATUS_REL = APP_SUPPORT_REL / "update-status.json"
MIGRATION_STATE_REL = APP_SUPPORT_REL / "desktop-migration.json"
UPDATER_ACTIVE_PHASES = frozenset({"downloading", "installing", "installed"})
PRIVATE_RUNTIME_SPAWN_EVENTS = frozenset(
    {
        "runtime.start",
        "runtime.start.receipt",
        "runtime.start.receipt.accepted",
        "runtime.start.final_presence",
        "runtime.login_path",
    }
)
RECOVERY_ENTRY_EVENTS = frozenset({"runtime.prepare", "endpoint.query", "endpoint.fast_path.adopted"})
RETRY_RECOVERY_TIMEOUT_WAIT_SECONDS = 150
MAX_ENDPOINT_HELPER_DURATION_SECONDS = 20.0
MAX_ENDPOINT_HELPER_TICKS = 20
ENDPOINT_HELPER_PYTHON_NAME_RE = re.compile(r"^python(?:3(?:\.[0-9]+)?)?$")
ENDPOINT_HELPER_EXACT_ARGS = ("-I", "-B", "-m", "vibe", "desktop", "endpoint", "--json")
SAFE_BOOTSTRAP_FIELD_KEYS = frozenset({"outcome", "ms", "attempt"})
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


@dataclass(frozen=True)
class ProcessSample:
    pid: int
    ppid: int
    origin: str  # "desktop_private_tree" | "script_install_generation"
    role: str  # "service" | "ui" | "cli_helper" | "other"
    rel_exe: str
    args_summary: str


VALID_MODES = frozenset(
    {
        "first_open",
        "case_d",
        "case_d_retry",
        "all",
        "case_a",
        "case_b",
        "case_c",
        "case_e",
        "cases_a_e",
        "cases_a_e_with_d",
        "migration_smoke",
        "rc8_proof",
        "rc8_migration_rows",
        "browser_phone",
    }
)
SECOND_TAG_REQUIRED_MODES = frozenset(
    {
        "case_d",
        "case_d_retry",
        "all",
        "case_c",
        "cases_a_e",
        "cases_a_e_with_d",
        "rc8_proof",
        "rc8_migration_rows",
    }
)


def resolve_mode(raw_mode: str, upgrade_tag: str) -> str:
    """Resolve workflow_dispatch `mode` fail-closed against `upgrade_release_tag`."""
    value = (raw_mode or "").strip().lower()
    has_upgrade = bool((upgrade_tag or "").strip())
    if not value or value == "auto":
        return "case_d" if has_upgrade else "first_open"
    if value not in VALID_MODES:
        raise ValueError(f"Unsupported mode: {value!r}")
    if value in SECOND_TAG_REQUIRED_MODES and not has_upgrade:
        raise ValueError(f"mode={value} requires upgrade_release_tag")
    return value


def parse_bounded_int(raw: str, *, default: int, minimum: int, maximum: int, name: str) -> int:
    text = (raw or "").strip()
    if not text:
        return default
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError(f"Invalid integer for {name}: {raw!r}")
    value = int(text)
    if not (minimum <= value <= maximum):
        raise ValueError(f"{name} must be between {minimum} and {maximum}, got {value}")
    return value


def _prefixes(path: Path) -> tuple[str, ...]:
    logical = str(path)
    resolved = str(path.resolve())
    return (logical,) if logical == resolved else (logical, resolved)


def _extract_rel_path(text: str, prefixes: tuple[str, ...], label: str) -> str:
    for prefix in prefixes:
        marker = prefix + "/"
        idx = text.find(marker)
        if idx >= 0:
            tail = text[idx + len(marker) :].split(None, 1)[0]
            if tail and ".." not in Path(tail).parts and SAFE_TOKEN_RE.fullmatch(tail):
                return f"{label}/{tail}"
            return f"{label}/<redacted>"
        if prefix in text:
            return label
    return "<other>"


def _classify_role(cmd: str) -> str:
    if "vibe.ui_server" in cmd and "run_ui_server" in cmd:
        return "ui"
    if "service_main.py" in cmd or re.search(r"(?:^|\s|/)main\.py(?:\s|$)", cmd):
        return "service"
    if (
        " -m vibe" in cmd
        or "/bin/vibe" in cmd
        or "__restart-supervisor" in cmd
        or "__desktop-claim-pipe" in cmd
    ):
        return "cli_helper"
    return "other"


def is_read_only_endpoint_helper(cmd: str, private_prefixes: tuple[str, ...]) -> bool:
    """Match only Desktop's exact read-only `python -I -B -m vibe desktop endpoint --json` helper."""
    stripped = cmd.strip()
    for prefix in private_prefixes:
        marker = prefix + "/"
        if not stripped.startswith(marker):
            continue
        remainder = stripped[len(marker) :]
        parts = remainder.split(None, 1)
        if len(parts) != 2:
            return False
        rel_exe, rest = parts
        if ".." in Path(rel_exe).parts:
            return False
        if ENDPOINT_HELPER_PYTHON_NAME_RE.fullmatch(Path(rel_exe).name) is None:
            return False
        return tuple(rest.split()) == ENDPOINT_HELPER_EXACT_ARGS
    return False


def _summarize_args(cmd: str, role: str) -> str:
    if role == "ui":
        return "vibe.ui_server"
    if role == "service":
        return "service_main"
    if role == "read_only_endpoint_helper":
        return "desktop endpoint --json"
    for marker in (
        "desktop endpoint",
        "__desktop-claim-pipe",
        "__restart-supervisor",
        "start --desktop-receipt",
        "start --no-open-browser",
        "vibe start",
        "vibe stop",
        "vibe restart",
        "vibe upgrade",
    ):
        if marker in cmd:
            return marker
    return role


def parse_home_processes(
    ps_output: str,
    home: Path,
    avibe_home: Path,
    *,
    uv_python: Path | None = None,
) -> list[ProcessSample]:
    """Parse `/bin/ps -axo pid=,ppid=,command=` for processes under this isolated home."""
    private_prefixes = _prefixes(home / PRIVATE_RUNTIME_REL)
    script_prefixes = _prefixes(avibe_home / "runtime/install-generations")
    uv_python_prefixes = _prefixes(uv_python) if uv_python is not None else ()
    samples: list[ProcessSample] = []
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        pid_str, ppid_str, cmd = parts
        if not (re.fullmatch(r"[1-9][0-9]*", pid_str) and re.fullmatch(r"[0-9]+", ppid_str)):
            continue
        origin: str | None = None
        matched_prefixes: tuple[str, ...] = ()
        label = ""
        if any(p in cmd for p in private_prefixes):
            origin = "desktop_private_tree"
            matched_prefixes = private_prefixes
            label = "trees.noindex"
        elif any(p in cmd for p in script_prefixes):
            origin = "script_install_generation"
            matched_prefixes = script_prefixes
            label = "install-generations"
        elif uv_python_prefixes and any(p in cmd for p in uv_python_prefixes):
            candidate_role = _classify_role(cmd)
            if candidate_role in {"ui", "service", "cli_helper"}:
                origin = "script_install_generation"
                matched_prefixes = uv_python_prefixes
                label = "uv-python"
        if origin is None:
            continue
        rel_exe = _extract_rel_path(cmd, matched_prefixes, label)
        if origin == "desktop_private_tree" and is_read_only_endpoint_helper(cmd, private_prefixes):
            role = "read_only_endpoint_helper"
        else:
            role = _classify_role(cmd)
        samples.append(
            ProcessSample(
                pid=int(pid_str),
                ppid=int(ppid_str),
                origin=origin,
                role=role,
                rel_exe=rel_exe,
                args_summary=_summarize_args(cmd, role),
            )
        )
    return samples


def scan_home_processes(
    home: Path,
    avibe_home: Path,
    *,
    uv_python: Path | None = None,
    strict: bool = False,
) -> list[ProcessSample]:
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid=,command="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if strict:
            raise base.AttachAssertionError("process_scan_unavailable") from exc
        return []
    ps_output = result.stdout.decode("utf-8", errors="replace")
    if strict and (result.returncode != 0 or not ps_output.strip()):
        raise base.AttachAssertionError("process_scan_unavailable")
    samples = parse_home_processes(ps_output, home, avibe_home, uv_python=uv_python)
    seen_pids = {s.pid for s in samples}
    # Fallback for UI/service processes whose argv[0] resolves outside install-generations
    # and uv_python (e.g. a system/Homebrew interpreter running a venv's vibe.ui_server).
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        pid_str, ppid_str, cmd = parts
        if not (re.fullmatch(r"[1-9][0-9]*", pid_str) and re.fullmatch(r"[0-9]+", ppid_str)):
            continue
        pid = int(pid_str)
        if pid in seen_pids:
            continue
        role = _classify_role(cmd)
        if role not in {"ui", "service"}:
            continue
        info = inspect_pid_origin(pid, home, avibe_home)
        if info["origin"] in {"desktop_private_tree", "script_install_generation"}:
            samples.append(
                ProcessSample(
                    pid=pid,
                    ppid=int(ppid_str),
                    origin=info["origin"],
                    role=role,
                    rel_exe=info["rel_exe"],
                    args_summary=_summarize_args(cmd, role),
                )
            )
            seen_pids.add(pid)
    return samples


def parse_lsof_listener_pids(lsof_output: str) -> tuple[int, ...]:
    pids: set[int] = set()
    for line in lsof_output.splitlines():
        if line.startswith("p") and re.fullmatch(r"[1-9][0-9]*", line[1:]):
            pids.add(int(line[1:]))
    return tuple(sorted(pids))


def port_listener_pids(port: int = base.PORT) -> tuple[int, ...]:
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    return parse_lsof_listener_pids(result.stdout.decode("utf-8", errors="replace"))


def parse_lsof_cwd_and_txt(lsof_output: str) -> tuple[str, tuple[str, ...]]:
    cwd = ""
    txts: list[str] = []
    current_fd = ""
    for line in lsof_output.splitlines():
        if line.startswith("f"):
            current_fd = line[1:]
        elif line.startswith("n"):
            path = line[1:]
            if current_fd == "cwd":
                cwd = path
            elif current_fd == "txt":
                txts.append(path)
    return cwd, tuple(txts)


def inspect_pid_origin(pid: int, home: Path, avibe_home: Path) -> dict[str, str]:
    """Verify a PID's origin from `/bin/ps` command AND `/usr/sbin/lsof` cwd/txt paths."""
    if type(pid) is not int or pid <= 0:
        return {"origin": "invalid", "rel_exe": "<invalid>", "cwd_scope": "invalid"}
    ps_res = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "command="],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    cmd = ps_res.stdout.decode("utf-8", errors="replace").strip()
    lsof_res = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-p", str(pid), "-a", "-d", "cwd,txt", "-Fn"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    cwd, txts = parse_lsof_cwd_and_txt(lsof_res.stdout.decode("utf-8", errors="replace"))
    return classify_pid_paths(cmd, cwd, txts, home, avibe_home)


def classify_pid_paths(
    cmd: str,
    cwd: str,
    txts: tuple[str, ...],
    home: Path,
    avibe_home: Path,
) -> dict[str, str]:
    private_prefixes = _prefixes(home / PRIVATE_RUNTIME_REL)
    script_prefixes = _prefixes(avibe_home / "runtime/install-generations")
    home_prefixes = _prefixes(home)
    avibe_prefixes = _prefixes(avibe_home)

    all_text = "\n".join([cmd, cwd, *txts])
    if any(p in all_text for p in private_prefixes):
        origin = "desktop_private_tree"
        rel_exe = _extract_rel_path(cmd, private_prefixes, "trees.noindex")
        if rel_exe == "<other>":
            for path in txts:
                cand = _extract_rel_path(path, private_prefixes, "trees.noindex")
                if cand != "<other>":
                    rel_exe = cand
                    break
    elif any(p in cmd for p in script_prefixes) or any(any(p in t for p in script_prefixes) for t in txts):
        origin = "script_install_generation"
        rel_exe = _extract_rel_path(cmd, script_prefixes, "install-generations")
        if rel_exe == "<other>":
            for path in txts:
                cand = _extract_rel_path(path, script_prefixes, "install-generations")
                if cand != "<other>":
                    rel_exe = cand
                    break
    else:
        origin = "other"
        rel_exe = "<other>"

    if any(cwd.startswith(p) for p in private_prefixes):
        cwd_scope = "desktop_private_tree"
    elif any(cwd.startswith(p) for p in script_prefixes):
        cwd_scope = "script_install_generation"
    elif any(cwd.startswith(p) for p in avibe_prefixes):
        cwd_scope = "avibe_home"
    elif any(cwd.startswith(p) for p in home_prefixes):
        cwd_scope = "isolated_home"
    elif cwd:
        cwd_scope = "other"
    else:
        cwd_scope = "unknown"
    return {"origin": origin, "rel_exe": rel_exe, "cwd_scope": cwd_scope}


class ProcessPollRecorder:
    """1-second background observer tracking home processes and `/ready` throughout a variant."""

    def __init__(
        self,
        home: Path,
        avibe_home: Path,
        *,
        uv_python: Path | None = None,
        interval_seconds: float = 1.0,
        scanner=None,
        ready_probe=None,
        app_alive_probe=None,
    ) -> None:
        self._home = home
        self._avibe_home = avibe_home
        self._interval = interval_seconds
        self._scanner = scanner or (lambda: scan_home_processes(home, avibe_home, uv_python=uv_python))
        self._ready_probe = ready_probe or (lambda: intel_smoke.local_json("/ready"))
        self._app_alive_probe = app_alive_probe or (lambda: True)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at = 0.0
        self._lock = threading.Lock()

        self.ticks = 0
        self.max_desktop_private_count = 0
        self.desktop_private_ticks = 0
        self.first_desktop_private_sec: float | None = None
        self._desktop_private_seen: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.endpoint_helper_ticks = 0
        self._endpoint_helper_pids: dict[int, dict[str, Any]] = {}
        self._endpoint_helper_alive_last_tick = False
        self.max_total_services = 0
        self.max_total_uis = 0
        self.ready_down_ticks = 0
        self.ready_ever_had_desktop_runtime_id = False
        self.first_desktop_runtime_id_sec: float | None = None
        self.app_died_during_poll = False

    def poll_once(self, elapsed: float | None = None) -> None:
        sec = round(time.monotonic() - self._started_at, 1) if elapsed is None else round(elapsed, 1)
        samples = self._scanner()
        ready = self._ready_probe()
        app_alive = bool(self._app_alive_probe())

        desktop_all = [s for s in samples if s.origin == "desktop_private_tree"]
        helper_procs = [s for s in desktop_all if s.role == "read_only_endpoint_helper"]
        desktop_procs = [s for s in desktop_all if s.role != "read_only_endpoint_helper"]
        services = [s for s in samples if s.role == "service"]
        uis = [s for s in samples if s.role == "ui"]

        with self._lock:
            self.ticks += 1
            if not app_alive:
                self.app_died_during_poll = True
            if len(services) > self.max_total_services:
                self.max_total_services = len(services)
            if len(uis) > self.max_total_uis:
                self.max_total_uis = len(uis)

            self._endpoint_helper_alive_last_tick = bool(helper_procs)
            if helper_procs:
                self.endpoint_helper_ticks += 1
                for proc in helper_procs:
                    rec = self._endpoint_helper_pids.get(proc.pid)
                    if rec is None:
                        self._endpoint_helper_pids[proc.pid] = {
                            "first_seen_sec": sec,
                            "last_seen_sec": sec,
                            "ticks": 1,
                        }
                    else:
                        rec["last_seen_sec"] = sec
                        rec["ticks"] += 1

            if desktop_procs:
                self.desktop_private_ticks += 1
                if len(desktop_procs) > self.max_desktop_private_count:
                    self.max_desktop_private_count = len(desktop_procs)
                if self.first_desktop_private_sec is None:
                    self.first_desktop_private_sec = sec
                for proc in desktop_procs:
                    key = (proc.role, proc.rel_exe, proc.args_summary)
                    entry = self._desktop_private_seen.get(key)
                    if entry is None:
                        self._desktop_private_seen[key] = {
                            "role": proc.role,
                            "rel_exe": proc.rel_exe,
                            "args_summary": proc.args_summary,
                            "first_seen_sec": sec,
                            "pids": {proc.pid},
                        }
                    else:
                        entry["pids"].add(proc.pid)

            if not (isinstance(ready, dict) and ready.get("ready") is True):
                self.ready_down_ticks += 1
            elif "desktop_runtime_id" in ready or "desktop_ui_runtime_id" in ready:
                self.ready_ever_had_desktop_runtime_id = True
                if self.first_desktop_runtime_id_sec is None:
                    self.first_desktop_runtime_id_sec = sec

    def start(self) -> None:
        self._started_at = time.monotonic()
        self.poll_once(0.0)

        def _loop() -> None:
            while not self._stop.wait(self._interval):
                try:
                    self.poll_once()
                except Exception:
                    pass

        self._thread = threading.Thread(target=_loop, name="case-d-poller", daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            seen = [
                {
                    "role": item["role"],
                    "rel_exe": item["rel_exe"],
                    "args_summary": item["args_summary"],
                    "first_seen_sec": item["first_seen_sec"],
                    "pid_count": len(item["pids"]),
                }
                for item in sorted(self._desktop_private_seen.values(), key=lambda x: (x["first_seen_sec"], x["role"]))
            ]
            max_helper_duration = max(
                (round(max(item["last_seen_sec"] - item["first_seen_sec"], 0.0), 1) for item in self._endpoint_helper_pids.values()),
                default=0.0,
            )
            max_helper_ticks = max(
                (int(item["ticks"]) for item in self._endpoint_helper_pids.values()),
                default=0,
            )
            return {
                "ticks": self.ticks,
                "desktop_private_ever_appeared": bool(seen),
                "desktop_private_ticks": self.desktop_private_ticks,
                "max_desktop_private_count": self.max_desktop_private_count,
                "first_desktop_private_sec": self.first_desktop_private_sec,
                "desktop_private_processes_seen": seen,
                "read_only_endpoint_helper": {
                    "count": len(self._endpoint_helper_pids),
                    "ticks": self.endpoint_helper_ticks,
                    "max_duration_sec": max_helper_duration,
                    "max_pid_ticks": max_helper_ticks,
                    "still_alive_at_end": self._endpoint_helper_alive_last_tick,
                },
                "max_total_services_seen": self.max_total_services,
                "max_total_uis_seen": self.max_total_uis,
                "ready_down_ticks": self.ready_down_ticks,
                "ready_ever_had_desktop_runtime_id": self.ready_ever_had_desktop_runtime_id,
                "first_desktop_runtime_id_sec": self.first_desktop_runtime_id_sec,
                "app_died_during_poll": self.app_died_during_poll,
            }


def format_bootstrap_lines(text: str, *, skip_lines: int = 0, limit: int = 200) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines()[skip_lines:]:
        match = base.BOOTSTRAP_RECORD_RE.fullmatch(raw)
        if not match:
            continue
        event = match.group("event")
        app_ver = match.group("app")
        app_token = app_ver if SAFE_TOKEN_RE.fullmatch(app_ver) else "<redacted>"
        parts = [event, f"app={app_token}"]
        for key, value in base.BOOTSTRAP_FIELD_RE.findall(match.group("fields")):
            if key in SAFE_BOOTSTRAP_FIELD_KEYS and SAFE_TOKEN_RE.fullmatch(value):
                parts.append(f"{key}={value}")
        lines.append(" ".join(parts))
        if len(lines) >= limit:
            break
    return lines


def extract_private_runtime_spawn_events(bootstrap_lines: list[str]) -> list[str]:
    """Return formatted bootstrap.log lines that indicate a private Runtime spawn attempt."""
    matched: list[str] = []
    for line in bootstrap_lines:
        event = line.split(None, 1)[0] if line.strip() else ""
        if event in PRIVATE_RUNTIME_SPAWN_EVENTS:
            matched.append(line)
    return matched


def is_successful_navigation_line(line: str) -> bool:
    """Match a formatted bootstrap line for `runtime.start.navigation` with `outcome=success`."""
    tokens = line.split()
    return bool(tokens) and tokens[0] == "runtime.start.navigation" and "outcome=success" in tokens[1:]


def analyze_desktop_attachment(variant_id: str, bootstrap_lines: list[str]) -> dict[str, Any]:
    """Verify Desktop stayed attached or completed recovery navigation after leaving Workbench."""
    last_recovery_idx: int | None = None
    last_nav_success_idx: int | None = None
    for idx, line in enumerate(bootstrap_lines):
        event = line.split(None, 1)[0] if line.strip() else ""
        if event in RECOVERY_ENTRY_EVENTS:
            last_recovery_idx = idx
        elif is_successful_navigation_line(line):
            last_nav_success_idx = idx

    recovery_entered = last_recovery_idx is not None
    reconnected = last_nav_success_idx is not None and (
        last_recovery_idx is None or last_nav_success_idx > last_recovery_idx
    )
    if variant_id == "retry_with_service_down":
        state = "reconnected" if reconnected else "awaiting_retry_tap_after_timeout"
        ok = True
    elif variant_id == "long_gap":
        state = "reconnected" if reconnected else "recovery_unconfirmed"
        ok = reconnected
    elif recovery_entered:
        state = "reconnected" if reconnected else "recovery_failed"
        ok = reconnected
    else:
        state = "stayed_attached_no_recovery_triggered"
        ok = True
    return {
        "state": state,
        "recovery_entered": recovery_entered,
        "reconnected": reconnected,
        "ok": ok,
    }


def summarize_private_tree_diff(
    before_tree: dict[str, base.FileEntry] | None,
    after_tree: dict[str, base.FileEntry] | None,
) -> dict[str, Any]:
    """Compare Application Support/bot.avibe.desktop/runtime/trees.noindex before vs after."""
    if before_tree is None or after_tree is None:
        return {
            "observed": False,
            "mutated": False,
            "added_count": 0,
            "removed_count": 0,
            "modified_count": 0,
            "sample": [],
        }
    added, removed, modified = base.diff_tree(before_tree, after_tree)
    return {
        "observed": True,
        "mutated": bool(added or removed or modified),
        "added_count": len(added),
        "removed_count": len(removed),
        "modified_count": len(modified),
        "sample": base._safe_rel_names(added | removed | modified, limit=25),
    }


def find_updater_staging_dirs(app: Path, binary: Path) -> tuple[str, ...]:
    """Scan both app.parent (update_install.rs current.parent) and binary.parent (Contents/MacOS)."""
    found: set[str] = set()
    for label, directory in (("app_parent", app.parent), ("macos_bin", binary.parent)):
        if directory.is_dir():
            for entry in directory.glob(".avibe-update-*"):
                found.add(f"{label}/{entry.name}")
    return tuple(sorted(found))


def cli_generations_untouched_by_desktop(
    *,
    launcher_before_desktop: str,
    generations_before_desktop: tuple[str, ...],
    launcher_after_desktop_open: str,
    generations_after_desktop_open: tuple[str, ...],
    launcher_after_upgrade: str,
    generations_after_upgrade: tuple[str, ...],
    launcher_after_settle: str,
    generations_after_settle: tuple[str, ...],
) -> bool:
    """Verify Desktop never altered `~/.local/bin/vibe` or added/replaced install generations.

    Allows `vibe`'s own `collect_install_generations()` to retire predecessor generations
    during the post-upgrade settle window, provided the launcher symlink stays unchanged,
    the active upgraded generation remains present, and no new generation appears.
    """
    if launcher_after_desktop_open != launcher_before_desktop:
        return False
    if generations_after_desktop_open != generations_before_desktop:
        return False
    if launcher_after_settle != launcher_after_upgrade:
        return False
    after_upgrade_set = set(generations_after_upgrade)
    after_settle_set = set(generations_after_settle)
    if not after_settle_set or not after_settle_set.issubset(after_upgrade_set):
        return False
    active_gen_match = re.search(r"install-generations/([^/]+)/", launcher_after_upgrade)
    if active_gen_match is not None and active_gen_match.group(1) not in after_settle_set:
        return False
    return True


def evaluate_variant(
    *,
    variant_id: str,
    expected_version: str,
    initial_service_pid: int,
    action_exit_code: int,
    poll_summary: dict[str, Any],
    final_service_pid: int | None,
    final_ui_pid: int | None,
    final_service_alive: bool,
    final_ui_alive: bool,
    final_service_origin: dict[str, str],
    final_ui_origin: dict[str, str],
    final_service_count: int,
    final_ui_count: int,
    final_port_listeners: tuple[int, ...],
    final_ready: dict[str, Any],
    final_health: dict[str, Any],
    final_version: dict[str, Any],
    desktop_alive: bool,
    bootstrap_lines_during_variant: list[str],
    final_desktop_private_count: int = 0,
    private_tree_diff: dict[str, Any] | None = None,
    upgrade_checks: dict[str, Any] | None = None,
    retry_checks: dict[str, Any] | None = None,
    migration_journal_exists: bool = False,
) -> dict[str, Any]:
    """Evaluate one Case D variant; returns a structured PASS/FAIL verdict with exact failure reasons."""
    failures: list[str] = []
    spawn_events = extract_private_runtime_spawn_events(bootstrap_lines_during_variant)
    attachment = analyze_desktop_attachment(variant_id, bootstrap_lines_during_variant)
    tree_diff = private_tree_diff or summarize_private_tree_diff(None, None)
    helper_info = poll_summary.get("read_only_endpoint_helper") or {
        "count": 0,
        "ticks": 0,
        "max_duration_sec": 0.0,
        "max_pid_ticks": 0,
        "still_alive_at_end": False,
    }

    if action_exit_code != 0:
        failures.append(f"action_exit_{action_exit_code}")
    if poll_summary["desktop_private_ever_appeared"]:
        failures.append("desktop_private_runtime_appeared")
    if (
        helper_info.get("still_alive_at_end")
        or (helper_info.get("max_duration_sec") or 0.0) > MAX_ENDPOINT_HELPER_DURATION_SECONDS
        or (helper_info.get("max_pid_ticks") or 0) > MAX_ENDPOINT_HELPER_TICKS
    ):
        failures.append("read_only_endpoint_helper_hung")
    if final_desktop_private_count != 0:
        failures.append("final_desktop_private_process_alive")
    if spawn_events:
        failures.append("bootstrap_private_runtime_spawn_logged")
    if tree_diff.get("mutated"):
        failures.append("private_tree_mutated")
    if migration_journal_exists:
        failures.append("unexpected_migration_journal_created")
    if poll_summary["ready_ever_had_desktop_runtime_id"]:
        failures.append("ready_had_desktop_runtime_id")
    if not desktop_alive or poll_summary["app_died_during_poll"]:
        failures.append("desktop_app_exited")
    if not attachment["ok"]:
        failures.append("desktop_did_not_reconnect")
    if final_service_pid is None or not final_service_alive:
        failures.append("final_service_not_alive")
    elif final_service_pid == initial_service_pid:
        failures.append("service_did_not_restart")
    if final_ui_pid is None or not final_ui_alive:
        failures.append("final_ui_not_alive")
    if final_service_count != 1:
        failures.append(f"final_service_count_{final_service_count}")
    if final_ui_count != 1:
        failures.append(f"final_ui_count_{final_ui_count}")
    if len(final_port_listeners) != 1 or (final_ui_pid is not None and final_port_listeners != (final_ui_pid,)):
        failures.append(f"port_listener_count_{len(final_port_listeners)}")
    if final_service_origin.get("origin") != "script_install_generation":
        failures.append(f"service_origin_{final_service_origin.get('origin', 'unknown')}")
    if final_ui_origin.get("origin") != "script_install_generation":
        failures.append(f"ui_origin_{final_ui_origin.get('origin', 'unknown')}")
    if not base.is_unmanaged_ready(final_ready):
        if isinstance(final_ready, dict) and ("desktop_runtime_id" in final_ready or "desktop_ui_runtime_id" in final_ready):
            failures.append("final_ready_desktop_managed")
        else:
            failures.append("final_ready_not_ready")
    if not (isinstance(final_health, dict) and final_health.get("status") == "ok"):
        failures.append("final_health_not_ok")
    if not isinstance(final_version, dict) or final_version.get("current") != expected_version:
        failures.append("final_version_mismatch")
    if isinstance(final_version, dict) and final_version.get("managed_by") is not None:
        failures.append("final_managed_by_desktop")

    if upgrade_checks is not None:
        if not upgrade_checks.get("vibe_version_ok"):
            failures.append("cli_vibe_version_mismatch")
        if not upgrade_checks.get("launcher_switched"):
            failures.append("cli_launcher_not_switched")
        if not upgrade_checks.get("updater_cli_untouched"):
            failures.append("desktop_updater_touched_cli")
        if not upgrade_checks.get("updater_idle"):
            failures.append("desktop_updater_active")

    if retry_checks is not None:
        if not retry_checks.get("retry_tap_clicked"):
            failures.append("retry_tap_not_clicked")
        if not retry_checks.get("service_stayed_down_during_hold"):
            failures.append("service_did_not_stay_down_during_hold")
        if retry_checks.get("retry_tap_clicked") and not retry_checks.get("auto_reconnected_after_start"):
            failures.append("retry_did_not_auto_reconnect_after_start")

    status = "pass" if not failures else "fail"
    desktop_seen = poll_summary["desktop_private_processes_seen"]
    if desktop_seen:
        proc_desc = ", ".join(
            f"{p['role']}({p['args_summary']} @ {p['rel_exe']} t={p['first_seen_sec']}s)"
            for p in desktop_seen[:6]
        )
        what_desktop_did = (
            f"Desktop spawned {poll_summary['max_desktop_private_count']} private-runtime process(es): {proc_desc}; "
            f"final service origin={final_service_origin.get('origin')}, managed_by={final_version.get('managed_by')}, "
            f"version={final_version.get('current')}, app_alive={desktop_alive}."
        )
    elif spawn_events or tree_diff.get("mutated"):
        what_desktop_did = (
            f"0 trees.noindex processes caught on 1s ps poll, but private-runtime spawn evidence appeared: "
            f"bootstrap_spawn_events={spawn_events[:4]}, private_tree_diff={tree_diff.get('sample', [])[:6]}."
        )
    elif status == "pass":
        extra = ""
        if helper_info.get("count"):
            extra += (
                f" read_only_endpoint_helper={helper_info['count']} "
                f"(max {helper_info['max_duration_sec']}s / {helper_info['max_pid_ticks']} ticks, exited cleanly)."
            )
        if retry_checks is not None:
            extra += (
                f" Try-again clicked via {retry_checks.get('retry_tap_method')} "
                f"(service stayed down 60s after tap, auto_reconnected_after_start={retry_checks.get('auto_reconnected_after_start')})."
            )
        if attachment["state"] == "reconnected":
            desktop_conn = "Desktop stayed alive and reconnected"
        elif attachment["state"] == "stayed_attached_no_recovery_triggered":
            desktop_conn = "Desktop stayed alive (no recovery triggered)"
        else:
            desktop_conn = f"Desktop stayed alive ({attachment['state']})"
        what_desktop_did = (
            f"{desktop_conn}; 0 trees.noindex runtime processes, 0 spawn events, 0 private-tree mutations "
            f"over {poll_summary['ticks']}s poll; 1 script service + 1 UI ({expected_version}) on port {base.PORT}, "
            f"unmanaged /ready.{extra}"
        )
    else:
        what_desktop_did = (
            f"0 trees.noindex processes seen, but invariant failed ({', '.join(failures)}); "
            f"final service origin={final_service_origin.get('origin')}, version={final_version.get('current')}, "
            f"app_alive={desktop_alive}."
        )

    return {
        "variant": variant_id,
        "status": status,
        "failures": failures,
        "what_desktop_did": what_desktop_did,
        "action_exit_code": action_exit_code,
        "expected_version": expected_version,
        "final_version": final_version.get("current") if isinstance(final_version, dict) else None,
        "final_managed_by": final_version.get("managed_by") if isinstance(final_version, dict) else None,
        "final_service_pid_changed": final_service_pid is not None and final_service_pid != initial_service_pid,
        "final_service_origin": final_service_origin,
        "final_ui_origin": final_ui_origin,
        "final_service_count": final_service_count,
        "final_ui_count": final_ui_count,
        "final_port_listener_count": len(final_port_listeners),
        "final_ready_unmanaged": base.is_unmanaged_ready(final_ready),
        "desktop_alive": desktop_alive,
        "desktop_attachment": attachment,
        "poll": poll_summary,
        "read_only_endpoint_helper": helper_info,
        "bootstrap_events_during_variant": bootstrap_lines_during_variant[:40],
        "bootstrap_private_spawn_events": spawn_events,
        "private_tree_diff": tree_diff,
        "migration_journal_absent": not migration_journal_exists,
        "upgrade_checks": upgrade_checks,
        "retry_checks": retry_checks,
    }


def render_case_d_markdown(
    tag: str,
    upgrade_tag: str,
    variants: list[dict[str, Any]],
) -> str:
    lines = [
        f"## Case D: CLI restart / upgrade / long-gap with Desktop open ({tag} -> {upgrade_tag})",
        "",
        "| Variant | Status | Max Desktop-tree procs | Final origin | Final version | What Desktop did |",
        "| --- | --- | ---: | --- | --- | --- |",
    ]
    for v in variants:
        poll = v.get("poll") or {}
        max_desktop = poll.get("max_desktop_private_count")
        max_desktop_str = "n/a" if max_desktop is None else str(max_desktop)
        origin = (v.get("final_service_origin") or {}).get("origin", "unknown")
        what = str(v.get("what_desktop_did", "")).replace("|", "/").replace("\n", " ")
        lines.append(
            f"| {v['variant']} | {str(v['status']).upper()} | {max_desktop_str} "
            f"| {origin} | {v.get('final_version') or 'none'} | {what} |"
        )
    return "\n".join(lines) + "\n"


def inspect_updater_status(status_path: Path) -> tuple[str | None, bool]:
    """Read top-level `phase` and active-install indicators from `update-status.json`.

    `LocalInstall` carries `{target, started_at, shell_pid, restarting_at}` without
    its own `phase` field; the phase belongs to the enclosing `UpdateStatusRecord`
    and any non-null `install` object itself indicates an active local update.
    """
    if not status_path.exists() and not status_path.is_symlink():
        return None, False
    if status_path.is_symlink() or not status_path.is_file():
        return "<invalid>", True
    try:
        raw_status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return "<unreadable>", True
    if not isinstance(raw_status, dict):
        return "<invalid>", True
    raw_phase = raw_status.get("phase")
    top_phase = raw_phase if isinstance(raw_phase, str) else None
    local_install_present = raw_status.get("install") is not None
    remote_req = raw_status.get("remote_request")
    remote_phase = remote_req.get("phase") if isinstance(remote_req, dict) and isinstance(remote_req.get("phase"), str) else None
    active = (
        (top_phase in UPDATER_ACTIVE_PHASES)
        or local_install_present
        or (remote_phase in UPDATER_ACTIVE_PHASES)
    )
    return top_phase, active


def build_aborted_variant_verdict(
    variant_id: str,
    reason: str,
    poll_snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a fail verdict for an aborted variant, preserving any recorded poll evidence."""
    failures = [reason]
    if poll_snapshot is None:
        poll_data: dict[str, Any] = {
            "observed": False,
            "ticks": 0,
            "desktop_private_ever_appeared": None,
            "max_desktop_private_count": None,
            "desktop_private_processes_seen": [],
        }
        what = f"Variant {variant_id} aborted with {reason} before process polling started (observations unavailable)."
    else:
        poll_data = {"observed": True, **poll_snapshot}
        if poll_snapshot.get("desktop_private_ever_appeared"):
            failures.append("desktop_private_runtime_appeared")
            proc_desc = ", ".join(
                f"{p['role']}({p['args_summary']} @ {p['rel_exe']} t={p['first_seen_sec']}s)"
                for p in (poll_snapshot.get("desktop_private_processes_seen") or [])[:6]
            )
            what = (
                f"Variant {variant_id} aborted with {reason}; Desktop spawned "
                f"{poll_snapshot.get('max_desktop_private_count')} private-runtime process(es) before abort: {proc_desc}."
            )
        else:
            what = (
                f"Variant {variant_id} aborted with {reason}; 0 trees.noindex processes observed "
                f"over {poll_snapshot.get('ticks', 0)}s poll before abort."
            )
    return {
        "variant": variant_id,
        "status": "fail",
        "failures": failures,
        "what_desktop_did": what,
        "poll": poll_data,
        "final_service_origin": {"origin": "unknown"},
        "final_version": None,
    }


def _seed_disable_auto_update(home: Path) -> Path:
    pref_path = home / AUTO_UPDATE_REL
    pref_path.parent.mkdir(parents=True, exist_ok=True)
    pref_path.write_text('{"enabled":false}\n', encoding="utf-8")
    return pref_path


def _install_generations(avibe_home: Path) -> tuple[str, ...]:
    gen_dir = avibe_home / "runtime/install-generations"
    if not gen_dir.is_dir():
        return ()
    return tuple(sorted(p.name for p in gen_dir.iterdir()))


def _install_cli_wheel(wheel: Path, case_root: Path, avibe_home: Path, bin_dir: Path, service_env: dict[str, str]) -> Path:
    intel_smoke.require(base.INSTALL_SCRIPT.is_file())
    install_env = {**service_env, "AVIBE_INSTALL_PACKAGE_SPEC": str(wheel)}
    result = subprocess.run(
        ["/bin/bash", str(base.INSTALL_SCRIPT)],
        cwd=case_root,
        env=install_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise base.AttachAssertionError(f"install_exit_{result.returncode}")
    vibe_bin = bin_dir / "vibe"
    intel_smoke.require(
        vibe_bin.is_file()
        and os.access(vibe_bin, os.X_OK)
        and vibe_bin.resolve().is_relative_to(avibe_home.resolve())
    )
    return vibe_bin


def _start_cli_service(vibe_bin: Path, case_root: Path, service_env: dict[str, str]) -> None:
    res = subprocess.run(
        [str(vibe_bin), "start", "--no-open-browser"],
        cwd=case_root,
        env=service_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    if res.returncode != 0:
        raise base.AttachAssertionError(f"script_start_exit_{res.returncode}")
    intel_smoke.wait_for(
        lambda: base.is_unmanaged_ready(intel_smoke.local_json("/ready"))
        and intel_smoke.local_json("/health").get("status") == "ok",
        90,
    )


def _safe_read_pid(path: Path) -> int | None:
    try:
        return base.read_pid_file(path)
    except ValueError:
        return None


def _teardown_variant(
    *,
    home: Path,
    avibe_home: Path,
    case_root: Path,
    vibe_bin: Path,
    service_env: dict[str, str],
    desktop_env: dict[str, str],
    manifest: dict[str, Any],
    app_proc: subprocess.Popen[bytes] | None,
    app_pgid: int | None,
    app_known_members: dict[int, str],
) -> None:
    cleanup_error: BaseException | None = None
    try:
        base.cleanup_app_process_group(app_proc, app_pgid, app_known_members)
    except BaseException as exc:
        cleanup_error = exc
    # Stop any Desktop private runtime that recovery may have spawned.
    try:
        intel_smoke.stop_bundled_runtime(home, manifest, desktop_env)
    except Exception:
        pass
    if vibe_bin.is_file():
        subprocess.run(
            [str(vibe_bin), "stop"],
            cwd=case_root,
            env=service_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    # Wait for port 5123 to clear before the next variant starts.
    try:
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 20)
    except TimeoutError:
        pass
    if cleanup_error is not None:
        raise cleanup_error


def _run_one_variant(
    *,
    variant_id: str,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    initial_wheel: Path,
    initial_version: str,
    target_wheel: Path | None,
    expected_version: str,
    app: Path,
    binary: Path,
    desktop_version: str,
    manifest: dict[str, Any],
    long_gap_seconds: int,
    post_gap_poll_seconds: int,
    poll_capture: dict[str, Any] | None = None,
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    case_root.mkdir(parents=True, exist_ok=True)
    home, avibe_home, bin_dir, _launch_agents, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    auto_pref_path = _seed_disable_auto_update(home)
    vibe_bin = _install_cli_wheel(initial_wheel, case_root, avibe_home, bin_dir, service_env)
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known_members: dict[int, str] = {}
    poller: ProcessPollRecorder | None = None

    try:
        _start_cli_service(vibe_bin, case_root, service_env)
        initial_service_pid = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        initial_ui_pid = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        launcher_before_desktop = os.readlink(vibe_bin)
        generations_before_desktop = _install_generations(avibe_home)

        app_proc = subprocess.Popen(
            [binary],
            env=desktop_env,
            cwd=case_root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        app_pgid = app_proc.pid
        app_known_members.update(base.pgid_member_entries(app_pgid))

        bootstrap_log = home / base.BOOTSTRAP_LOG_REL

        def attached() -> bool:
            assert app_proc is not None
            if app_proc.poll() is not None:
                raise base.AttachAssertionError(f"{variant_id}_app_exited_before_attach")
            if not bootstrap_log.is_file() or bootstrap_log.is_symlink():
                return False
            complete, _ = base.bootstrap_attach_complete(bootstrap_log.read_text(encoding="utf-8", errors="replace"))
            return complete

        intel_smoke.wait_for(attached, 180)
        time.sleep(2)
        app_known_members.update(base.pgid_member_entries(app_pgid))
        initial_log_line_count = len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines())
        private_tree_root = home / PRIVATE_RUNTIME_REL
        private_tree_before = base.snapshot_tree(private_tree_root)

        launcher_after_desktop_open = os.readlink(vibe_bin)
        generations_after_desktop_open = _install_generations(avibe_home)

        poller = ProcessPollRecorder(
            home,
            avibe_home,
            uv_python=uv_python,
            interval_seconds=1.0,
            app_alive_probe=lambda: app_proc is not None and app_proc.poll() is None,
        )
        poller.start()

        action_exit = 0
        upgrade_checks: dict[str, Any] | None = None
        retry_checks: dict[str, Any] | None = None

        if variant_id == "restart":
            res = subprocess.run(
                [str(vibe_bin), "restart"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
            action_exit = res.returncode
            # Wait for the old service PID to be replaced and /ready to answer again (up to 60s).
            try:
                intel_smoke.wait_for(
                    lambda: (
                        (_safe_read_pid(avibe_home / "runtime/vibe.pid") not in (None, initial_service_pid))
                        and intel_smoke.local_json("/ready").get("ready") is True
                    ),
                    60,
                )
            except TimeoutError:
                pass
            time.sleep(post_gap_poll_seconds)

        elif variant_id == "upgrade":
            assert target_wheel is not None
            # Release discovery and the target avibe-os wheel are pinned locally
            # (never reading live PyPI/GitHub release feeds). Transitive Python
            # dependencies resolve from the shared UV_CACHE_DIR or, for versions
            # bumped between tags, from PyPI verified against exact == and
            # --hash=sha256: pins inside the verified wheel's embedded
            # vibe/dependency_constraints.txt.
            advertised = case_root / "latest.json"
            advertised.write_text('{"info":{"version":"9999.0.0"}}\n', encoding="utf-8")
            upgrade_env = {
                **service_env,
                "AVIBE_UPDATE_METADATA_URL": advertised.as_uri(),
                "AVIBE_UPGRADE_PACKAGE_SPEC": str(target_wheel),
            }
            res = subprocess.run(
                [str(vibe_bin), "upgrade"],
                cwd=case_root,
                env=upgrade_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=300,
                check=False,
            )
            action_exit = res.returncode
            try:
                intel_smoke.wait_for(
                    lambda: (
                        (_safe_read_pid(avibe_home / "runtime/vibe.pid") not in (None, initial_service_pid))
                        and intel_smoke.local_json("/ready").get("ready") is True
                    ),
                    60,
                )
            except TimeoutError:
                pass
            launcher_after_upgrade = os.readlink(vibe_bin)
            generations_after_upgrade = _install_generations(avibe_home)
            time.sleep(post_gap_poll_seconds)
            launcher_after_settle = os.readlink(vibe_bin)
            generations_after_settle = _install_generations(avibe_home)

            ver_cmd = subprocess.run(
                [str(vibe_bin), "version"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            ver_out = ver_cmd.stdout.decode("utf-8", errors="replace")
            auto_pref = json.loads(auto_pref_path.read_text(encoding="utf-8"))
            staging_dirs = find_updater_staging_dirs(app, binary)
            status_path = home / UPDATE_STATUS_REL
            updater_phase, updater_active = inspect_updater_status(status_path)
            app_info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
            upgrade_checks = {
                "method": "vibe_upgrade_pinned_local_wheel_hashed_constraints",
                "vibe_version_ok": ver_cmd.returncode == 0 and expected_version in ver_out,
                "launcher_switched": launcher_after_upgrade != launcher_before_desktop,
                "updater_cli_untouched": cli_generations_untouched_by_desktop(
                    launcher_before_desktop=launcher_before_desktop,
                    generations_before_desktop=generations_before_desktop,
                    launcher_after_desktop_open=launcher_after_desktop_open,
                    generations_after_desktop_open=generations_after_desktop_open,
                    launcher_after_upgrade=launcher_after_upgrade,
                    generations_after_upgrade=generations_after_upgrade,
                    launcher_after_settle=launcher_after_settle,
                    generations_after_settle=generations_after_settle,
                ),
                "updater_idle": (
                    not bool(auto_pref.get("enabled"))
                    and not staging_dirs
                    and not updater_active
                    and app_info.get("CFBundleShortVersionString") == desktop_version
                ),
                "updater_phase": updater_phase,
                "staging_dirs": list(staging_dirs),
            }

        elif variant_id == "long_gap":
            stop_res = subprocess.run(
                [str(vibe_bin), "stop"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
            # Wait for the original script service & UI PIDs to exit (do NOT wait on
            # port 5123 empty because Desktop recovery may grab port 5123 during the gap).
            try:
                intel_smoke.wait_for(
                    lambda: not base.pid_alive(initial_service_pid) and not base.pid_alive(initial_ui_pid),
                    30,
                )
            except TimeoutError:
                pass
            time.sleep(long_gap_seconds)
            start_res = subprocess.run(
                [str(vibe_bin), "start", "--no-open-browser"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=False,
            )
            action_exit = stop_res.returncode if stop_res.returncode != 0 else start_res.returncode
            time.sleep(post_gap_poll_seconds)

        elif variant_id == "retry_with_service_down":
            stop_res = subprocess.run(
                [str(vibe_bin), "stop"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
            try:
                intel_smoke.wait_for(
                    lambda: not base.pid_alive(initial_service_pid) and not base.pid_alive(initial_ui_pid),
                    30,
                )
            except TimeoutError:
                pass
            # Poll up to RETRY_RECOVERY_TIMEOUT_WAIT_SECONDS (150s, past 3-miss + 120s
            # DEFAULT_READY_TIMEOUT) until the recovery card's #retry ('Try again') button
            # appears in AXWebArea, then click it semantically via AXPress -> CGEvent fallback.
            retry_click: dict[str, Any] = {"found": False, "clicked": False, "method": "none"}
            wait_deadline = time.monotonic() + RETRY_RECOVERY_TIMEOUT_WAIT_SECONDS
            while time.monotonic() < wait_deadline:
                if app_proc.poll() is not None:
                    break
                retry_click = ax_helper.click_matching_element(
                    app_proc.pid,
                    roles=frozenset({"AXButton"}),
                    in_web_area=True,
                    dom_ids=frozenset({"retry"}),
                    label_substrings=("try again", "重试"),
                    require_frame=True,
                    verify_after=lambda nodes: not ax_helper.match_nodes(
                        nodes,
                        roles=frozenset({"AXButton"}),
                        in_web_area=True,
                        dom_ids=frozenset({"retry"}),
                        label_substrings=("try again", "重试"),
                        require_frame=True,
                    ),
                    settle_seconds=1.0,
                )
                if retry_click.get("clicked"):
                    break
                time.sleep(2.0)

            # Hold post_gap_poll_seconds (60s) AFTER the tap while BootstrapTrigger::Retry's
            # 120s reconnect loop is active: service must stay down and 0 private runtime spawns.
            time.sleep(post_gap_poll_seconds)
            stayed_down = (
                not intel_smoke.occupied()
                and intel_smoke.local_json("/ready").get("ready") is not True
            )
            log_lines_before_start = (
                len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines())
                if bootstrap_log.is_file()
                else initial_log_line_count
            )
            start_res = subprocess.run(
                [str(vibe_bin), "start", "--no-open-browser"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=False,
            )
            action_exit = stop_res.returncode if stop_res.returncode != 0 else start_res.returncode
            # Wait up to 45s for Desktop's active Retry loop to reconnect on its own.
            reconnect_deadline = time.monotonic() + min(45, max(20, post_gap_poll_seconds))
            auto_reconnected = False
            while time.monotonic() < reconnect_deadline:
                post_start_lines = (
                    format_bootstrap_lines(
                        bootstrap_log.read_text(encoding="utf-8", errors="replace"),
                        skip_lines=log_lines_before_start,
                    )
                    if bootstrap_log.is_file()
                    else []
                )
                if any(is_successful_navigation_line(line) for line in post_start_lines):
                    auto_reconnected = True
                    break
                time.sleep(1.5)
            retry_checks = {
                "retry_tap_status": "clicked" if retry_click.get("clicked") else str(retry_click.get("reason") or "not_clicked"),
                "retry_tap_clicked": bool(retry_click.get("clicked")),
                "retry_tap_method": str(retry_click.get("method") or "none"),
                "retry_command": "bootstrap_retry (desktop/src-tauri/src/lib.rs:1676)",
                "service_stayed_down_during_hold": stayed_down,
                "auto_reconnected_after_start": auto_reconnected,
            }
        else:
            raise ValueError(f"Unknown Case D variant: {variant_id}")

        poll_summary = poller.stop()
        if poll_capture is not None:
            poll_capture["snapshot"] = poll_summary
        poller = None

        private_tree_after = base.snapshot_tree(private_tree_root)
        private_tree_diff = summarize_private_tree_diff(private_tree_before, private_tree_after)

        final_samples = scan_home_processes(home, avibe_home, uv_python=uv_python)
        final_service_count = sum(1 for s in final_samples if s.role == "service")
        final_ui_count = sum(1 for s in final_samples if s.role == "ui")
        final_desktop_private_count = sum(1 for s in final_samples if s.origin == "desktop_private_tree")
        final_service_pid = _safe_read_pid(avibe_home / "runtime/vibe.pid")
        final_ui_pid = _safe_read_pid(avibe_home / "runtime/vibe-ui.pid")
        final_service_origin = (
            inspect_pid_origin(final_service_pid, home, avibe_home)
            if final_service_pid is not None
            else {"origin": "missing", "rel_exe": "<missing>", "cwd_scope": "missing"}
        )
        final_ui_origin = (
            inspect_pid_origin(final_ui_pid, home, avibe_home)
            if final_ui_pid is not None
            else {"origin": "missing", "rel_exe": "<missing>", "cwd_scope": "missing"}
        )
        final_listeners = port_listener_pids(base.PORT)
        final_ready = intel_smoke.local_json("/ready")
        final_health = intel_smoke.local_json("/health")
        final_version = intel_smoke.local_json("/api/version")
        desktop_alive = app_proc.poll() is None
        bootstrap_text = bootstrap_log.read_text(encoding="utf-8", errors="replace") if bootstrap_log.is_file() else ""
        variant_bootstrap_lines = format_bootstrap_lines(bootstrap_text, skip_lines=initial_log_line_count)

        app_known_members.update(base.pgid_member_entries(app_pgid))
        return evaluate_variant(
            variant_id=variant_id,
            expected_version=expected_version,
            initial_service_pid=initial_service_pid,
            action_exit_code=action_exit,
            poll_summary=poll_summary,
            final_service_pid=final_service_pid,
            final_ui_pid=final_ui_pid,
            final_service_alive=final_service_pid is not None and base.pid_alive(final_service_pid),
            final_ui_alive=final_ui_pid is not None and base.pid_alive(final_ui_pid),
            final_service_origin=final_service_origin,
            final_ui_origin=final_ui_origin,
            final_service_count=final_service_count,
            final_ui_count=final_ui_count,
            final_port_listeners=final_listeners,
            final_ready=final_ready,
            final_health=final_health,
            final_version=final_version,
            desktop_alive=desktop_alive,
            bootstrap_lines_during_variant=variant_bootstrap_lines,
            final_desktop_private_count=final_desktop_private_count,
            private_tree_diff=private_tree_diff,
            upgrade_checks=upgrade_checks,
            retry_checks=retry_checks,
            migration_journal_exists=(home / MIGRATION_STATE_REL).exists(),
        )
    finally:
        if poller is not None:
            stopped_poll = poller.stop()
            if poll_capture is not None:
                poll_capture["snapshot"] = stopped_poll
            poller = None
        _teardown_variant(
            home=home,
            avibe_home=avibe_home,
            case_root=case_root,
            vibe_bin=vibe_bin,
            service_env=service_env,
            desktop_env=desktop_env,
            manifest=manifest,
            app_proc=app_proc,
            app_pgid=app_pgid,
            app_known_members=app_known_members,
        )


def _pep440_sort_key(version: str) -> tuple[int, int, int, int, int]:
    match = re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:(?:-rc\.|rc)(0|[1-9][0-9]*))?", version.strip())
    if match is None:
        raise ValueError(f"Unsupported Avibe package version: {version!r}")
    rc = match.group(4)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)), 1 if rc is None else 0, 0 if rc is None else int(rc))


def select_forward_upgrade_pair(
    primary_version: str,
    primary_wheel: Path,
    peer_version: str,
    peer_wheel: Path,
) -> tuple[str, Path, str, Path]:
    """Always orient Case D's `upgrade` variant older -> newer (never downgrade)."""
    if _pep440_sort_key(primary_version) <= _pep440_sort_key(peer_version):
        return primary_version, primary_wheel, peer_version, peer_wheel
    return peer_version, peer_wheel, primary_version, primary_wheel


def run_case_d(
    *,
    evidence: base.Evidence,
    root: Path,
    tag: str,
    desktop_version: str,
    package_version: str,
    upgrade_tag: str,
    upgrade_package_version: str,
    initial_wheel: Path,
    upgrade_wheel: Path,
    app: Path,
    binary: Path,
    manifest: dict[str, Any],
    long_gap_seconds: int,
    post_gap_poll_seconds: int,
    include_retry_variant: bool = False,
) -> list[dict[str, Any]]:
    uv_cache = root / "d-uv-cache"
    uv_python = root / "d-uv-python"
    uv_cache.mkdir(parents=True, exist_ok=True)
    uv_python.mkdir(parents=True, exist_ok=True)

    upg_from_ver, upg_from_wheel, upg_to_ver, upg_to_wheel = select_forward_upgrade_pair(
        package_version, initial_wheel, upgrade_package_version, upgrade_wheel
    )
    specs: list[tuple[str, str, Path, str, Path | None, str]] = [
        ("restart", "case_d_restart", initial_wheel, package_version, None, package_version),
        ("upgrade", "case_d_upgrade", upg_from_wheel, upg_from_ver, upg_to_wheel, upg_to_ver),
        ("long_gap", "case_d_long_gap", initial_wheel, package_version, None, package_version),
    ]
    if include_retry_variant:
        specs.append(
            ("retry_with_service_down", "case_d_retry_with_service_down", initial_wheel, package_version, None, package_version)
        )
    results: list[dict[str, Any]] = []
    any_failed = False

    for variant_id, stage_name, start_wheel, start_version, target_wheel, expected_version in specs:
        started = time.monotonic()
        evidence.data["verdicts"][stage_name] = "fail"
        poll_capture: dict[str, Any] = {}
        try:
            verdict = _run_one_variant(
                variant_id=variant_id,
                case_root=root / f"d-{variant_id}",
                uv_cache=uv_cache,
                uv_python=uv_python,
                initial_wheel=start_wheel,
                initial_version=start_version,
                target_wheel=target_wheel,
                expected_version=expected_version,
                app=app,
                binary=binary,
                desktop_version=desktop_version,
                manifest=manifest,
                long_gap_seconds=long_gap_seconds,
                post_gap_poll_seconds=post_gap_poll_seconds,
                poll_capture=poll_capture,
            )
            if verdict["status"] == "pass":
                evidence.data["verdicts"][stage_name] = "pass"
            else:
                any_failed = True
                if not evidence.data["failure_reason"]:
                    evidence.data["failure_reason"] = f"case_d_{variant_id}_{verdict['failures'][0]}"
        except Exception as exc:
            any_failed = True
            reason = exc.reason if isinstance(exc, base.AttachAssertionError) else type(exc).__name__
            if not evidence.data["failure_reason"]:
                evidence.data["failure_reason"] = f"case_d_{variant_id}_{reason}"
            verdict = build_aborted_variant_verdict(variant_id, reason, poll_capture.get("snapshot"))
        finally:
            evidence.data["ms"][stage_name] = round((time.monotonic() - started) * 1000)
        results.append(verdict)

    evidence.data["case_d"] = {
        "upgrade_tag": upgrade_tag,
        "long_gap_seconds": long_gap_seconds,
        "post_gap_poll_seconds": post_gap_poll_seconds,
        "variants": results,
    }
    evidence.data["case_d_markdown"] = render_case_d_markdown(tag, upgrade_tag, results)
    if any_failed:
        raise base.AttachAssertionError(evidence.data["failure_reason"] or "case_d_failed")
    return results
