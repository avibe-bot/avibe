"""Hosted-only, read-only proof that Desktop first-open adopts a script-installed service."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Any

try:
    from scripts import smoke_published_intel_desktop as intel_smoke
except ImportError:  # pragma: no cover - direct invocation from scripts/
    import smoke_published_intel_desktop as intel_smoke  # type: ignore[no-redef]

REPO = intel_smoke.REPO
ARM = intel_smoke.ARM
PORT = intel_smoke.PORT
MAX_WHEEL_BYTES = 256 * 1024 * 1024
REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "install.sh"
BOOTSTRAP_LOG_REL = Path("Library/Application Support/bot.avibe.desktop/bootstrap.log")
LAUNCH_AGENTS_REL = Path("Library/LaunchAgents")
RESULT_FILENAME = "desktop-first-open-attach.json"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
BOOTSTRAP_RECORD_RE = re.compile(
    r'^(?P<ts>\S+) (?P<event>[A-Za-z0-9_.-]+) app="(?P<app>(?:\\.|[^"\\])*)"'
    r'(?P<fields>(?: [A-Za-z0-9_.-]+="(?:\\.|[^"\\])*")*)$'
)
BOOTSTRAP_FIELD_RE = re.compile(r' ([A-Za-z0-9_.-]+)="((?:\\.|[^"\\])*)"')
JXA_QUIT_BY_PID = (
    'ObjC.import("AppKit");\n'
    "function run(argv) {\n"
    '  const raw = String(argv[0] ?? "");\n'
    '  if (!/^[1-9][0-9]*$/.test(raw)) { throw new Error("invalid_pid"); }\n'
    "  const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(raw));\n"
    '  if (!app || app.isNil()) { throw new Error("app_not_found"); }\n'
    '  if (ObjC.unwrap(app.bundleIdentifier) !== "bot.avibe.desktop") { throw new Error("bundle_mismatch"); }\n'
    '  if (!app.terminate) { throw new Error("terminate_refused"); }\n'
    "}\n"
)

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
)


class AttachAssertionError(ValueError):
    """Structured failure raised by attach/post-quit checks."""

    def __init__(self, reason: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details or {}


@dataclass(frozen=True)
class AttachSnapshot:
    service_pid: int
    ui_pid: int
    avibe_files: tuple[str, ...]
    config_sha256: str
    launch_agents: tuple[str, ...]


class Evidence:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {
            "tag": None,
            "desktop_version": None,
            "package_version": None,
            "launch_mode": "direct_exec_after_assessment",
            "failure_reason": None,
            "bootstrap_events": [],
            "before_counts": None,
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
            self.data["failure_reason"] = exc.reason
            if exc.details:
                self.data["diff_summary"] = exc.details
            raise
        else:
            self.data["verdicts"][name] = "pass"
        finally:
            self.data["ms"][name] = round((time.monotonic() - started) * 1000)


def validate_release_tag(tag: str, event: str) -> tuple[str, str]:
    """Accept canonical stable (vX.Y.Z) or RC (gh-vX.Y.ZrcN) tags on dispatch only."""
    intel_smoke.require(event == "workflow_dispatch")
    rc_tag = intel_smoke._producer["RC_TAG"]
    stable_tag = intel_smoke._producer["STABLE_TAG"]
    intel_smoke.require(isinstance(tag, str) and (rc_tag.fullmatch(tag) is not None or stable_tag.fullmatch(tag) is not None))
    desktop_version = intel_smoke._producer["desktop_version_from_tag"](tag)
    package_version = intel_smoke._producer["package_version_from_release_tag"](tag)
    return desktop_version, package_version


def published_wheel_asset(tag: str, package_version: str, root: Path) -> tuple[str, str, int | None]:
    """Read the wheel asset's published SHA-256 digest from the GitHub Release API."""
    release = intel_smoke.api_json(f"releases/tags/{tag}", root)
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


def verified_wheel(tag: str, package_version: str, root: Path) -> Path:
    wheel_name, expected_digest, expected_size = published_wheel_asset(tag, package_version, root)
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


def list_tree_names(root: Path) -> tuple[str, ...]:
    if root.is_symlink():
        raise ValueError("Refusing symlinked snapshot root")
    if not root.exists():
        return ()
    if not root.is_dir():
        raise ValueError("Snapshot root is not a directory")
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root)
        for name in dirnames:
            rel = (rel_dir / name).as_posix() if rel_dir != Path(".") else name
            entries.append(rel + "/")
        for name in filenames:
            rel = (rel_dir / name).as_posix() if rel_dir != Path(".") else name
            entries.append(rel)
    return tuple(sorted(entries))


def take_snapshot(avibe_home: Path, launch_agents_dir: Path) -> AttachSnapshot:
    return AttachSnapshot(
        service_pid=read_pid_file(avibe_home / "runtime" / "vibe.pid"),
        ui_pid=read_pid_file(avibe_home / "runtime" / "vibe-ui.pid"),
        avibe_files=list_tree_names(avibe_home),
        config_sha256=sha256_file(avibe_home / "config" / "config.json"),
        launch_agents=list_tree_names(launch_agents_dir),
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


def assert_attach_invariants(
    before: AttachSnapshot,
    after: AttachSnapshot,
    ready_payload: dict[str, Any],
    health_payload: dict[str, Any],
    bootstrap_log_text: str,
    *,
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
    added_avibe = set(after.avibe_files) - set(before.avibe_files)
    removed_avibe = set(before.avibe_files) - set(after.avibe_files)
    added_agents = set(after.launch_agents) - set(before.launch_agents)
    removed_agents = set(before.launch_agents) - set(after.launch_agents)
    ready_ok = isinstance(ready_payload, dict) and ready_payload.get("product") == "avibe" and ready_payload.get("ready") is True
    ready_unmanaged = is_unmanaged_ready(ready_payload)
    health_ok = isinstance(health_payload, dict) and health_payload.get("status") == "ok"

    summary = {
        "bootstrap_ok": bootstrap_ok,
        "service_pid_unchanged": after.service_pid == before.service_pid,
        "ui_pid_unchanged": after.ui_pid == before.ui_pid,
        "service_alive": service_alive,
        "ui_alive": ui_alive,
        "ready_unmanaged": ready_unmanaged,
        "health_ok": health_ok,
        "config_sha256_unchanged": after.config_sha256 == before.config_sha256,
        "added_avibe_files": _safe_rel_names(added_avibe),
        "removed_avibe_files": _safe_rel_names(removed_avibe),
        "added_launch_agents": _safe_rel_names(added_agents),
        "removed_launch_agents": _safe_rel_names(removed_agents),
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
    if added_avibe or removed_avibe:
        raise AttachAssertionError("avibe_files_changed", summary)
    if added_agents or removed_agents:
        raise AttachAssertionError("launch_agents_changed", summary)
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
    if not (isinstance(ready_payload, dict) and ready_payload.get("product") == "avibe" and ready_payload.get("ready") is True):
        raise AttachAssertionError("ready_not_ready_after_quit")
    if not is_unmanaged_ready(ready_payload):
        raise AttachAssertionError("ready_has_desktop_runtime_id_after_quit")
    if not (isinstance(health_payload, dict) and health_payload.get("status") == "ok"):
        raise AttachAssertionError("health_not_ok_after_quit")


def _isolated_envs(root: Path) -> tuple[Path, Path, Path, Path, dict[str, str], dict[str, str]]:
    home = root / "h"
    avibe_home = home / ".avibe"
    bin_dir = home / ".local" / "bin"
    launch_agents = home / LAUNCH_AGENTS_REL
    tmp_dir = root / "t"
    xdg_config = home / ".config"
    xdg_cache = home / ".cache"
    xdg_data = home / ".local" / "share"
    xdg_state = home / ".local" / "state"
    uv_cache = root / "uv-cache"
    uv_python = root / "uv-python"

    for directory in (
        home, bin_dir, launch_agents, tmp_dir,
        xdg_config, xdg_cache, xdg_data, xdg_state,
        uv_cache, uv_python,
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
        "UV_CACHE_DIR": str(uv_cache),
        "UV_PYTHON_INSTALL_DIR": str(uv_python),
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


def _settled_before_snapshot(avibe_home: Path, launch_agents: Path, *, timeout: float = 30.0) -> AttachSnapshot:
    deadline = time.monotonic() + timeout
    previous: AttachSnapshot | None = None
    stable_ticks = 0
    while time.monotonic() < deadline:
        try:
            current = take_snapshot(avibe_home, launch_agents)
        except ValueError:
            previous = None
            stable_ticks = 0
            time.sleep(1)
            continue
        if (
            current == previous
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


def quit_app_gracefully(proc: subprocess.Popen[bytes], *, timeout: float = 30.0) -> None:
    """Request a normal AppKit quit for this exact child and require clean exit 0."""
    if proc.poll() is not None:
        raise AttachAssertionError("app_exited_before_quit")
    result = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", JXA_QUIT_BY_PID, "--", str(proc.pid)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        raise AttachAssertionError("app_quit_request_failed")
    try:
        exit_code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AttachAssertionError("app_quit_timeout") from exc
    if exit_code != 0:
        raise AttachAssertionError(f"app_quit_exit_{exit_code}")


def run(evidence: Evidence, root: Path) -> None:
    tag = os.environ.get("RELEASE_TAG", "")
    with evidence.stage("admission"):
        intel_smoke.require(
            os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("GITHUB_REPOSITORY") == REPO
            and platform.system() == "Darwin"
            and platform.machine() == "arm64"
        )
        desktop_version, package_version = validate_release_tag(tag, os.environ.get("GITHUB_EVENT_NAME", ""))
        evidence.data["tag"] = tag
        evidence.data["desktop_version"] = desktop_version
        evidence.data["package_version"] = package_version

    with evidence.stage("gui_session"):
        intel_smoke.require(os.getuid() != 0 and Path("/dev/console").stat().st_uid == os.getuid())
        intel_smoke.command("/bin/launchctl", "print", f"gui/{os.getuid()}")
        intel_smoke.require(not intel_smoke.occupied())

    downloads = root / "dl"
    downloads.mkdir()
    with evidence.stage("wheel_verify"):
        wheel = verified_wheel(tag, package_version, downloads)
    with evidence.stage("signed_checksums"):
        dmg_digest = intel_smoke.signed_digest(tag, ARM, downloads)
    with evidence.stage("dmg_checksum"):
        dmg = intel_smoke.verified_dmg(tag, ARM, dmg_digest, downloads)

    attribute = f"0081;{int(time.time()):x};Safari;"
    with evidence.stage("dmg_signature"):
        intel_smoke.quarantine(dmg, attribute)
        intel_smoke.command("/usr/bin/codesign", "--verify", "--strict", dmg)
    with evidence.stage("dmg_notarization"):
        intel_smoke.require(intel_smoke.command("/usr/sbin/spctl", "--status").strip() == b"assessments enabled")
        intel_smoke.notarized(dmg, "open")

    home, avibe_home, bin_dir, launch_agents, service_env, desktop_env = _isolated_envs(root)
    vibe_bin = bin_dir / "vibe"
    app_proc: subprocess.Popen[bytes] | None = None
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
            before = _settled_before_snapshot(avibe_home, launch_agents)
            evidence.data["before_counts"] = {
                "avibe_files": len(before.avibe_files),
                "launch_agents": len(before.launch_agents),
            }

        mount = root / "mount"
        mount.mkdir()
        app = root / "Avibe.app"
        with evidence.stage("app_install"):
            intel_smoke.command(
                "/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount, dmg
            )
            try:
                intel_smoke.command("/usr/bin/ditto", mount / "Avibe.app", app, timeout=90)
            finally:
                _detach_dmg(mount)
        with evidence.stage("app_signature"):
            intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", app, timeout=90)
        with evidence.stage("app_notarization"):
            intel_smoke.quarantine(app, attribute)
            intel_smoke.notarized(app, "exec")
        with evidence.stage("quarantine"):
            intel_smoke.require(
                intel_smoke.command("/usr/bin/xattr", "-p", "com.apple.quarantine", app).strip() == attribute.encode()
            )

        with evidence.stage("app_launch"):
            info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
            intel_smoke.require(info.get("CFBundleIdentifier") == "bot.avibe.desktop")
            intel_smoke.require(info.get("CFBundleShortVersionString") == desktop_version)
            executable = info.get("CFBundleExecutable", "")
            intel_smoke.require(isinstance(executable, str) and re.fullmatch(r"[A-Za-z0-9_-]+", executable) is not None)
            binary = app / "Contents/MacOS" / executable
            intel_smoke.require(intel_smoke.command("/usr/bin/lipo", "-archs", binary).strip() == b"arm64")
            try:
                app_proc = subprocess.Popen(
                    [binary],
                    env=desktop_env,
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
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
            bootstrap_text = bootstrap_log.read_text(encoding="utf-8", errors="replace")
            _, latest_events = bootstrap_attach_complete(bootstrap_text)
            evidence.data["bootstrap_events"] = latest_events[:30]
            after = take_snapshot(avibe_home, launch_agents)
            evidence.data["after_counts"] = {
                "avibe_files": len(after.avibe_files),
                "launch_agents": len(after.launch_agents),
            }
            summary = assert_attach_invariants(
                before,
                after,
                intel_smoke.local_json("/ready"),
                intel_smoke.local_json("/health"),
                bootstrap_text,
                service_alive=pid_alive(before.service_pid),
                ui_alive=pid_alive(before.ui_pid),
            )
            evidence.data["diff_summary"] = summary

        with evidence.stage("app_quit"):
            intel_smoke.require(app_proc is not None)
            assert app_proc is not None
            quit_app_gracefully(app_proc)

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
    finally:
        if app_proc is not None and app_proc.poll() is None:
            app_proc.kill()
            app_proc.wait(timeout=5)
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


def main() -> int:
    if os.environ.get("GITHUB_ACTIONS") != "true" or "RUNNER_TEMP" not in os.environ:
        return 1
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    evidence = Evidence()
    try:
        with TemporaryDirectory(prefix="foa-", dir=temp) as directory:
            run(evidence, Path(directory))
    except Exception:
        # Exceptions, HTTP, subprocess and state can contain paths or PII.
        return 1
    finally:
        text = json.dumps(evidence.data, indent=2) + "\n"
        (temp / RESULT_FILENAME).write_text(text, encoding="utf-8")
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
