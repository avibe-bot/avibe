from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from shutil import disk_usage
from uuid import uuid4

from packaging.utils import canonicalize_name

from vibe.launcher_path import (
    CURRENT_VIBE_EXECUTABLE_ENV,
    cache_running_vibe_path,
    get_running_vibe_path,
    is_usable_command_path,
    resolve_command_path,
)
from vibe.restart_state import RestartState
from vibe.package_shape import CORE_PACKAGE_NAME, LEGACY_CORE_PACKAGE_NAME

from config import paths as config_paths
from config.atomic_io import open_snapshot, read_snapshot, write_atomic
from core.install_integrity import (
    IntegrityResult,
    isolated_probe_environment,
    run_isolated_probe,
    verify_python_environment,
)
from core.windows_arch import WINDOWS_ARM64_UV_PYTHON, windows_native_arm64
from storage.lock import MigrationFileLock
from vibe import runtime as runtime_mod


logger = logging.getLogger(__name__)

PACKAGE_NAME = CORE_PACKAGE_NAME
LEGACY_PACKAGE_NAME = LEGACY_CORE_PACKAGE_NAME
PIP_DOWNLOAD_DEST_PLACEHOLDER = "{avibe-pip-download-destination}"
DEFAULT_UPDATE_METADATA_URL = f"https://pypi.org/pypi/{PACKAGE_NAME}/json"
# The download mirror's release index (docs/plans/release-download-mirror.md).
# Release candidates are GitHub-only `gh-vX.Y.ZrcN` releases, never on PyPI;
# their wheels are mirrored beside the index at `<root>releases/<tag>/<asset>`.
DEFAULT_RELEASE_INDEX_URL = "https://dl.avibe.bot/index/releases.signed.json"
RELEASE_INDEX_REPOSITORY = "avibe-bot/avibe"
_PRERELEASE_TAG_RE = re.compile(r"gh-v(?P<version>\d+\.\d+\.\d+rc\d+)")
SHOW_RUNTIME_SKIP_ENV = "VIBE_INSTALL_SKIP_SHOW_RUNTIME"
RUNTIME_PREPARE_AUTOMATIC_ENV = "VIBE_RUNTIME_PREPARE_AUTOMATIC"
DESKTOP_MANAGED_RUNTIME_ENV = "AVIBE_DESKTOP_MANAGED_RUNTIME"
TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}
UV_FALLBACK_BIN_DIRS = (".local/bin", ".cargo/bin")
# The fixed stable-launcher locations install.sh and install.ps1 choose from,
# in addition to PATH and uv's configured tool bin. Discovery checks these
# names; it never scans the filesystem.
INSTALLER_LAUNCHER_DIRS = ("~/.local/bin", "~/bin", "/usr/local/bin", "/opt/homebrew/bin")
UPGRADE_INSTALL_TIMEOUT_SECONDS = 2 * 60 * 60
# Lock waiters (restart, a second upgrade, install.sh activation) keep the
# shorter 30-minute bound so they do not wait silently for 2 hours behind a hung install.
UPGRADE_LOCK_WAIT_SECONDS = 30 * 60
# A slow interpreter download may finish; a hung one must not take the whole
# install bound from the Avibe install that follows it.
PYTHON_PATCH_UPGRADE_TIMEOUT_SECONDS = 10 * 60
UV_PYTHON_DIR_TIMEOUT_SECONDS = 30
RESTART_PENDING_GRACE_SECONDS = 5 * 60
DEFERRED_ACTIVATION_TIMEOUT_SECONDS = 5 * 60
# A CPython installation in uv's Python directory, named by its uv install key:
# a patch such as ``cpython-3.12.12-macos-aarch64-none`` or uv's minor-version
# link ``cpython-3.12-macos-aarch64-none``. Variant builds (freethreaded, debug)
# carry a ``+`` and are deliberately not matched.
_UV_MANAGED_CPYTHON_DIR_RE = re.compile(
    r"cpython-(?P<minor>\d+\.\d+)(?:\.\d+(?:(?:a|b|rc)\d+)?)?"
    r"-(?P<platform>[a-z0-9_]+-[a-z0-9_]+-[a-z0-9_]+)"
)
# A spec that names nothing but a package, so appending ``==<version>`` to it
# yields a requirement rather than a broken string. PEP 508 names only:
# anything with a path separator, a URL scheme, extras, a marker, or a version
# of its own is deliberately excluded. See `pinned_package_spec`.
_BARE_PACKAGE_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
# PEP 440-ish parser: release + optional pre-release (a/b/rc) + optional
# post + optional dev, plus a local version segment (``+local``) that we
# accept but ignore for ordering. Word forms (alpha/beta/preview) are listed
# before their single-letter aliases so the alternation does not match a bare
# leading letter (e.g. the "a" in "alpha").
_VERSION_RE = re.compile(
    r"^\s*v?(?P<release>\d+(?:\.\d+)*)"
    r"(?:[._-]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[._-]?(?P<pre_num>\d+)?)?"
    r"(?:[._-]?(?P<post>post)[._-]?(?P<post_num>\d+)?)?"
    r"(?:[._-]?(?P<dev>dev)[._-]?(?P<dev_num>\d+)?)?"
    r"(?:\+(?P<local>[a-z0-9._-]+))?\s*$",
    re.IGNORECASE,
)
# Relative ordering of pre-release stages: a/alpha < b/beta < c/rc/pre/preview.
_PRE_ORDER = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "c": 2,
    "rc": 2,
    "pre": 2,
    "preview": 2,
}


@dataclass(frozen=True)
class UpgradePlan:
    """A validated package-install command and its execution metadata."""

    command: list[str]
    env: dict[str, str] | None
    method: str
    preflight_command: list[str] | None = None
    preflight_fallback_command: list[str] | None = None
    activation: "AtomicActivation | None" = None
    preflight_error: str | None = None
    python_upgrade_command: list[str] | None = None
    release_spec_index: int | None = None
    pip_destination_probed: bool = False
    pip_destination: Path | None = None


WINDOWS_DESKTOP_DOWNLOAD_URLS = {
    "en": "https://avibe.bot/#download",
    "zh": "https://avibe.bot/?lang=zh#download",
}
WINDOWS_PIP_INSTALL = "windows_pip_install"


def windows_pip_self_update_blocked() -> bool:
    if os.name != "nt" or is_desktop_managed_runtime():
        return False
    from vibe.build_identity import get_build_identity
    from vibe.runtime import get_service_main_path

    # Source deployments may be marked by metadata; a checkout run directly
    # has a main.py entry instead of the packaged service_main.py.
    if get_build_identity().kind != "package" or get_service_main_path().name == "main.py":
        return False
    # A tool environment without its uv binary also falls back to in-place pip.
    return not (is_uv_tool_install(sys.executable) and find_uv_binary())


def self_update_block(*, language: str | None = None) -> dict[str, str] | None:
    if not windows_pip_self_update_blocked():
        return None
    from config.v2_config import V2Config
    from vibe.i18n import normalize_language, t

    if language is None:
        try:
            language = V2Config.load().language
        except Exception:
            # An unreadable config must not prevent the refusal.
            language = "en"
    language = normalize_language(language)
    return {"code": WINDOWS_PIP_INSTALL, "message": t(
        "update.windowsPipInstall", language, downloadUrl=WINDOWS_DESKTOP_DOWNLOAD_URLS.get(language, WINDOWS_DESKTOP_DOWNLOAD_URLS["en"]),
    )}


def upgrade_download_help(method: str, language: str = "en") -> str:
    """Actionable, value-free recovery advice shared by CLI and Web failures."""
    from vibe.i18n import t

    index_variable = "PIP_INDEX_URL" if method == "pip" else "UV_DEFAULT_INDEX"
    if os.name == "nt":
        proxy_command = '$env:HTTPS_PROXY="http://127.0.0.1:7890"; vibe upgrade'
        index_command = f'$env:{index_variable}="https://your-trusted-index.example/simple"; vibe upgrade'
    else:
        proxy_command = "HTTPS_PROXY=http://127.0.0.1:7890 vibe upgrade"
        index_command = f"{index_variable}=https://your-trusted-index.example/simple vibe upgrade"
    return t(
        "update.downloadHelp", language,
        proxyCommand=proxy_command, indexCommand=index_command,
    )


def upgrade_failure_help(failure: Exception, method: str, language: str = "en") -> str:
    """What a person can do about an update that failed with this error."""
    from vibe.i18n import t
    from vibe.release_dependencies import WrongFile

    return t("update.wrongFile", language) if isinstance(failure, WrongFile) else upgrade_download_help(method, language)


def package_space_detail(required: int, available: int, path: str, language: str = "en") -> str:
    from vibe.i18n import t

    # Same rounded-up deficit and location as the released startup refusal;
    # the update, not the running service, was prevented from starting.
    tenths = (required - available + 99_999_999) // 100_000_000
    return t("storage.update.insufficientSpaceUnchanged", language, need=f"{tenths // 10}.{tenths % 10} GB", path=path)


class UpgradeSpaceError(OSError):
    def __init__(self, required: int, available: int, path: Path, *, cache_hint_eligible: bool):
        self.cache_hint_eligible = cache_hint_eligible
        self.path = str(path)
        self.required_bytes = required
        self.available_bytes = available
        super().__init__(errno.ENOSPC, f"Upgrade requires {required} bytes free; {available} available")


def _uv_cache_path(plan: UpgradePlan, cwd: str | None) -> Path:
    # Ask the same executable with the install's environment/config: a shared
    # cache can be on a different disk. `uv cache dir` prints a path only.
    path = subprocess.check_output([plan.command[0], "cache", "dir"], env=plan.env, cwd=cwd,
                                   text=True, timeout=10).strip()
    if not path or not Path(path).is_absolute():
        raise ValueError("Cannot determine the uv cache disk")
    return Path(path)


def _pip_destination(plan: UpgradePlan, cwd: str | None) -> Path | None:
    if os.name != "posix" or plan.command[1:4] != ["-m", "pip", "install"]:
        return None
    try:
        result = subprocess.run(
            [plan.command[0], "-B", str(Path(__file__).with_name("_pip_install_space.py")), *plan.command[4:]],
            cwd=cwd, env=plan.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=3, check=True,
        )
        raw = json.loads(result.stdout)
        if isinstance(raw, str) and Path(raw).is_absolute():
            # Resolve symlinks before walking to an existing parent. Never
            # mistake an inaccessible directory for one that does not exist.
            path = Path(os.path.realpath(raw, strict=False))
            while True:
                try:
                    return path if stat.S_ISDIR(path.stat().st_mode) else None
                except FileNotFoundError:
                    if path == path.parent:
                        return None
                    path = path.parent
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        pass
    return None


def _check_package_space(plan: UpgradePlan, cwd: str | None) -> None:
    from vibe.release_dependencies import MAX_WHEEL_BYTES

    # Unpacked wheels and candidate each needed ~600 MiB on ARM. A copy may
    # require both allocations on one volume; the release wheel lives in temp.
    scratch = Path(tempfile.gettempdir())
    if plan.method == "pip":
        destination = plan.pip_destination if plan.pip_destination_probed else _pip_destination(plan, cwd)
        if destination is None:
            return  # Unknown destination: retain the released admission behavior.
        # Pip staging/cache policies vary. Only refuse on the proven candidate
        # volume; never charge an assumed extraction cache to another disk.
        try:
            available = disk_usage(destination).free
        except OSError:
            return  # A mount may have disappeared since the probe.
        required = 768 * 1024**2
        if available < required:
            raise UpgradeSpaceError(required, available, destination, cache_hint_eligible=False)
        return
    destination = plan.activation.candidate_launcher.parent if plan.activation else Path(sys.prefix)
    cache = _uv_cache_path(plan, cwd) if plan.method == "uv" else scratch
    volumes: dict[int, tuple[Path, int]] = {}
    uv_cache_device = None
    for path, budget, is_uv_cache in (
        (scratch, MAX_WHEEL_BYTES, False), (cache, 768 * 1024**2, plan.method == "uv"),
        (destination, 768 * 1024**2, False),
    ):
        while not path.exists() and path != path.parent:
            path = path.parent
        dev = path.stat().st_dev
        if is_uv_cache:
            uv_cache_device = dev
        volumes[dev] = (path, volumes.get(dev, (path, 0))[1] + budget)
    for dev, (path, required) in volumes.items():
        available = disk_usage(path).free
        if available < required:
            raise UpgradeSpaceError(required, available, path, cache_hint_eligible=dev == uv_cache_device)


def installer_no_space(output: str) -> bool:
    return bool(re.search(r"\b(?:ENOSPC|no space left on device|os error 28)\b", output, re.I))


class UpgradePythonError(Exception):
    """The selected pip wheel needs a newer interpreter, before pip has run."""

    def __init__(self, current: str, minimum: str, *, stable: bool) -> None:
        self.current = current
        self.minimum = minimum
        self.stable = stable
        super().__init__(f"This update requires Python {minimum} or later. Avibe is using Python {current}.")


def _check_pip_python(wheel: Path, requested: str, current: tuple[int, int]) -> None:
    """Only diagnose the unambiguous minor floor used by our published wheels."""
    import zipfile
    from email.parser import BytesHeaderParser

    from vibe.release_dependencies import MAX_METADATA_BYTES, _public_version

    # prepare_release has already verified the artifact and its constraints. Do
    # not fetch another index, inspect the installed distribution, or parse stderr.
    with zipfile.ZipFile(wheel) as archive:
        entries = [item for item in archive.infolist() if item.filename.endswith(".dist-info/METADATA")]
        if len(entries) != 1 or entries[0].file_size > MAX_METADATA_BYTES:
            raise ValueError("Invalid Avibe wheel metadata")
        metadata = BytesHeaderParser().parsebytes(archive.read(entries[0]))
    requirements = metadata.get_all("Requires-Python", [])
    if len(requirements) != 1:
        return
    # Exclusions, upper bounds and patch constraints are not a request to
    # change minor. Leave these (and invalid metadata) to pip's resolver.
    match = re.fullmatch(r">=\s*([1-9][0-9]?)\.(0|[1-9][0-9]?)(?:\.0)?", requirements[0].strip())
    if not match:
        return
    floor = (int(match[1]), int(match[2]))
    if current >= floor:
        return
    version = metadata.get("Version", "")
    release = _public_version(version)
    # The CLI can request the latest stable by name. An explicit URL or
    # local wheel is not a request to move to the public stable channel.
    stable = bool(release and release[2] and requested in (PACKAGE_NAME, f"{PACKAGE_NAME}=={version}"))
    raise UpgradePythonError(f"{current[0]}.{current[1]}", f"{floor[0]}.{floor[1]}", stable=stable)


def execute_upgrade_plan(
    plan: UpgradePlan,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    **run_kwargs: object,
) -> subprocess.CompletedProcess[str]:
    """Run a validated plan after its non-mutating preflight.

    The caller owns package mutation sequencing. This helper deliberately does
    not acquire a lifecycle lock: callers can run the plan synchronously while
    the existing restart supervisor owns any later activation.
    """

    if plan.preflight_error:
        raise ValueError(plan.preflight_error)
    _check_package_space(plan, run_kwargs.get("cwd"))
    preflight = preflight_upgrade_plan(plan, run=run, **run_kwargs)
    if preflight is not None:
        if preflight.returncode != 0:
            return preflight

    if plan.python_upgrade_command is not None:
        _upgrade_python_patch(plan.python_upgrade_command, env=plan.env, run=run, **run_kwargs)

    if plan.activation is not None:
        from vibe.install_generations import mark_install_generation

        mark_install_generation(plan.activation.candidate_launcher, os.getpid())
    if plan.release_spec_index is None:
        return run(plan.command, env=plan.env, **run_kwargs)
    from vibe import __version__
    from vibe.release_dependencies import prepare_release

    # Resolve and inspect the target, never constrain a new version with this
    # running version's lock. Keep downloads alive until the installer exits.
    with tempfile.TemporaryDirectory(prefix="avibe-release-") as scratch:
        command = list(plan.command)
        requested = command[plan.release_spec_index]
        spec, constraints = prepare_release(requested, Path(scratch), __version__)
        command[plan.release_spec_index] = spec
        if constraints is not None:
            if plan.method == "pip":
                # uv can select another Python. A repair may also use a
                # different interpreter. Only a forward pip upgrade is bound
                # to the currently running one.
                if command[0] == sys.executable and plan.preflight_command is None:
                    _check_pip_python(Path(spec), requested, sys.version_info[:2])
                # pip treats any --hash in a constraints file as enabling full
                # hash-check mode, including the core wheel. This path promises
                # exact versions, not a partially configured hash-only install.
                version_constraints = Path(scratch) / "version-constraints.txt"
                version_constraints.write_text(
                    "\n".join(
                        line.removesuffix("\\").rstrip()
                        for line in constraints.read_text(encoding="utf-8").splitlines()
                        if not line.lstrip().startswith("--hash=")
                    ) + "\n",
                    encoding="utf-8",
                )
                constraints = version_constraints
            command.extend(["--constraints" if plan.method == "uv" else "--constraint", str(constraints)])
        return run(command, env=plan.env, **run_kwargs)


def _upgrade_python_patch(
    command: list[str],
    *,
    env: dict[str, str] | None,
    run: Callable[..., subprocess.CompletedProcess[str]],
    **run_kwargs: object,
) -> None:
    """Move the interpreter's minor version to its newest patch, best effort.

    uv never moves an installed Python to a newer patch by itself, so without
    this a tool environment keeps the CPython and OpenSSL it was created with.
    The staged install that follows selects the newest installed patch. An
    older uv without ``python install --upgrade``, an offline machine, or a
    failed download leaves the installed patch in use and the upgrade goes on.
    """

    try:
        result = run(command, env=env, **{**run_kwargs, "timeout": PYTHON_PATCH_UPGRADE_TIMEOUT_SECONDS})
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Keeping the installed Python patch: %s failed: %s", shlex.join(command), exc)
        return
    output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
    if result.returncode != 0:
        logger.warning(
            "Keeping the installed Python patch (a newer one needs uv 0.9.10 or later and network access): "
            "%s exited %s: %s",
            shlex.join(command),
            result.returncode,
            output,
        )
        return
    logger.info("Python patch check: %s", output or "done")


def preflight_upgrade_plan(
    plan: UpgradePlan,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    **run_kwargs: object,
) -> subprocess.CompletedProcess[str] | None:
    """Resolve a plan without mutating the environment."""

    if plan.preflight_command is None:
        return None

    def run_preflight(command: list[str]) -> subprocess.CompletedProcess[str]:
        scratch_dir: str | None = None
        try:
            if PIP_DOWNLOAD_DEST_PLACEHOLDER in command:
                scratch_dir = tempfile.mkdtemp(prefix="avibe-pip-download-")
                command = [
                    scratch_dir if argument == PIP_DOWNLOAD_DEST_PLACEHOLDER else argument
                    for argument in command
                ]
            return run(command, env=plan.env, **run_kwargs)
        finally:
            if scratch_dir is not None:
                shutil.rmtree(scratch_dir, ignore_errors=True)

    preflight = run_preflight(plan.preflight_command)
    if (
        preflight.returncode == 0
        or plan.preflight_fallback_command is None
        or not _pip_dry_run_is_unsupported(preflight)
    ):
        return preflight

    return run_preflight(plan.preflight_fallback_command)


def _pip_dry_run_is_unsupported(result: subprocess.CompletedProcess[str]) -> bool:
    output = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
    return "--dry-run" in output and any(
        marker in output
        for marker in ("no such option", "unknown option", "unrecognized argument")
    )


@dataclass
class AtomicActivation:
    """A validated candidate and the stable launcher it will replace.

    ``committed`` becomes true immediately after the stable launcher is
    replaced. Callers use it to distinguish post-commit cleanup or reporting
    failures from pre-commit activation failures.
    """

    launcher: Path
    candidate_launcher: Path
    source_generation: Path | None = None
    committed: bool = field(default=False, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class LauncherActivationFailure:
    """A managed peer launcher that remained on its previous generation."""

    launcher: Path
    reason: str
    reason_code: str = "move_failed"


@dataclass(frozen=True)
class ActivationOutcome:
    """The committed activation and any managed peers left behind."""

    activated_launcher: Path
    peer_failures: tuple[LauncherActivationFailure, ...] = ()


def atomic_uv_install_root() -> Path:
    """Return the durable root for versioned uv tool environments."""

    return config_paths.get_vibe_remote_dir() / "runtime" / "install-generations"


def _install_lock_path() -> Path:
    return atomic_uv_install_root().expanduser().parent / ".install.lock"


@contextlib.contextmanager
def atomic_upgrade_lock(*, timeout_seconds: float = UPGRADE_LOCK_WAIT_SECONDS):
    """Serialize staged installation, launcher activation, and pruning."""

    with MigrationFileLock(_install_lock_path(), timeout_seconds=timeout_seconds):
        yield


def _install_details(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    target, started = raw.get("target"), raw.get("started_at")
    if not isinstance(started, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", started):
        return None
    target = target if isinstance(target, str) and 0 < len(target) <= 256 and _parse_version(target) else None
    details = {"target": target, "started_at": started}
    if isinstance(raw.get("running_version"), str):
        details["running_version"] = raw["running_version"]
    if raw.get("space_check") == "skipped_unknown_pip_destination":
        details["space_check"] = raw["space_check"]
    return details


def _publish_install_locked(details: dict) -> None:
    # MigrationFileLock writes a fresh PID on every outer acquire, including
    # launcher maintenance, but not on re-entry. The second line thus belongs
    # only to this acquisition. Don't replace the inode the OS is locking.
    try:
        with _install_lock_path().open("r+b") as handle:
            handle.seek(0, os.SEEK_END)
            handle.write(b"\n" + json.dumps(details).encode("ascii"))
    except OSError:
        logger.warning("Could not publish install progress", exc_info=True)


def record_install_locked(target: str | None, plan: UpgradePlan, cwd: str) -> UpgradePlan:
    from vibe import __version__

    details = {"target": target, "running_version": __version__,
               "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if plan.method == "pip":
        destination = _pip_destination(plan, cwd)
        plan = replace(plan, pip_destination_probed=True, pip_destination=destination)
        if destination is None:
            details["space_check"] = "skipped_unknown_pip_destination"
    _publish_install_locked(details)
    # An older restart no longer describes this attempt, even if this install fails.
    _save_install_handoff(_restart_handoff_path())
    return plan


def last_package_space_check() -> dict:
    details = _install_details(_status_record(_restart_handoff_path())) or {}
    return {"space_check": details["space_check"]} if "space_check" in details else {}


def _active_install() -> dict | None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(_install_lock_path(), flags), "rb", buffering=0) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            # Readers must not look like installers to one another. Probe this
            # very descriptor with a shared flock, or on Windows just read the
            # mandatory-locked byte. Neither waits on an installer.
            if os.name == "nt":
                try:
                    handle.read(1)
                    return None
                except PermissionError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return None
                except BlockingIOError:
                    pass
            handle.seek(1)
            _, separator, record = handle.read(4096).partition(b"\n")
            return _install_details(json.loads(record)) if separator else None
    except (OSError, ValueError, RecursionError):
        return None


def _restart_handoff_path() -> Path:
    return _install_lock_path().with_name("install-restart.json")


def _status_record(path: Path) -> dict:
    try:
        if not path.is_file():
            return {}
        with open_snapshot(path) as handle:
            raw = json.loads(handle.read(65536))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _save_install_handoff(path: Path, **owner: object) -> None:
    """Bind the install's display metadata to its exact next owner, before launch."""
    details = _active_install()
    if details:
        try:
            write_atomic(path, json.dumps({**details, **owner}))
        except OSError:
            logger.warning("Could not hand off install progress", exc_info=True)


def _replaced_processes() -> list[tuple[int, str]]:
    identities = []
    for path in (config_paths.get_runtime_ui_pid_path(), config_paths.get_runtime_pid_path()):
        if (pid := runtime_mod._read_pid_file(path)) and (token := runtime_mod.process_start_token(pid)):
            identities.append((pid, token))
    return identities


def record_install_restart_locked(job_id: str) -> None:
    _save_install_handoff(_restart_handoff_path(), job_id=job_id, replaced=_replaced_processes())


def record_install_blocked_locked() -> None:
    # Scheduling can fail before there is a job to own the result.
    _save_install_handoff(_restart_handoff_path(), state="installed_restart_blocked", replaced=_replaced_processes())


def resume_deferred_install_locked(candidate: Path) -> None:
    # Each waiting Windows helper belongs to its own candidate generation.
    details = _install_details(_status_record(candidate.with_name(".avibe-deferred-install.json")))
    if details:
        _publish_install_locked(details)


def upgrade_result(state: str, installed: str | None, running: str | None) -> dict:
    return {"state": state, "installed_version": installed, "running_version": running}


def install_restart_result(job_id: str) -> dict | None:
    record = _status_record(_restart_handoff_path())
    details = _install_details(record)
    if details and record.get("job_id") == job_id:
        return upgrade_result("installed_restart_pending", details["target"], details.get("running_version"))
    return None


def _current_space_refusal(result: dict) -> dict | None:
    # The UI may already have updated, but it cannot attest to the controller.
    # A later start clears the service's failure record.
    if refusal := result.get("startup_refusal"):
        failure = runtime_mod.service_start_failure()
        if failure and failure.get("startup_refusal") == refusal and not runtime_mod.running_service_version():
            return failure
    return None


def _observed_restart_result(result: dict, previous: str | None, current: str | None) -> dict | None:
    installed = result.get("installed_version")
    if _current_space_refusal(result):
        return result
    if current and current == installed:
        # A new Web UI can serve over the old, healthy controller after a
        # partial stop. Only the controller can attest to its release.
        if result.get("state") == "installed_and_running":
            return upgrade_result("installed_and_running", installed, current)
        service_version = runtime_mod.running_service_version()
        state = "installed_and_running" if service_version == installed else "installed_restart_blocked"
        return upgrade_result(state, installed, service_version)
    if result.get("state") == "installed_restart_blocked" and current == previous:
        return upgrade_result("installed_restart_blocked", installed, current)
    return None


def install_snapshot(running_version: str | None = None) -> tuple[dict | None, dict | None]:
    """Live install progress (released shape), and the outcome of its own restart."""
    record = _status_record(_restart_handoff_path())
    details = _install_details(record)
    if details and record.get("state") == "installed_restart_blocked":
        outcome = upgrade_result(record["state"], details["target"], details.get("running_version"))
        return None, _observed_restart_result(outcome, details.get("running_version"), running_version)
    if details and record.get("job_id"):
        path = runtime_mod.get_restart_status_path()
        job = _status_record(path)
        if job.get("job_id") == record["job_id"]:
            outcome = job.get("upgrade_result") or {}
            if restart_record_is_pending(job, path):
                return {"phase": "restarting", "target": details["target"], "started_at": details["started_at"]}, (
                    upgrade_result("installed_restart_pending", details["target"], running_version)
                )
            if isinstance(outcome, dict) and outcome.get("state") in {"installed_restart_blocked", "installed_and_running"}:
                return None, _observed_restart_result(outcome, details.get("running_version"), running_version)
    active = _active_install()
    if active:
        return {"phase": "installing", "target": active["target"], "started_at": active["started_at"]}, None
    return None, None


def blocked_upgrade_for_cli(version: str) -> dict | None:
    """A fresh CLI is already the installed code. Confirm a replaced process still lives."""
    record = _status_record(_restart_handoff_path())
    if record.get("state") == "installed_restart_blocked":
        outcome = upgrade_result(record["state"], record.get("target"), record.get("running_version"))
    elif record.get("job_id"):
        job = _status_record(runtime_mod.get_restart_status_path())
        outcome = job.get("upgrade_result") if job.get("job_id") == record["job_id"] else None
    else:
        return None
    if not isinstance(outcome, dict) or outcome.get("state") != "installed_restart_blocked":
        return None
    if outcome.get("installed_version") != version:
        return None
    if failure := _current_space_refusal(outcome):
        return {**outcome, "detail": failure["detail"]}
    replaced = record.get("replaced")
    if isinstance(replaced, list) and any(list(identity) in replaced for identity in _replaced_processes()):
        return outcome
    return None


def restart_is_pending() -> bool:
    """Whether a scheduled restart still owns the next activation boundary."""

    path = runtime_mod.get_restart_status_path()
    payload = runtime_mod.read_json(path)
    if not isinstance(payload, Mapping):
        return False
    return restart_record_is_pending(payload, path)


def restart_record_is_pending(
    payload: Mapping[str, object],
    path: Path,
    *,
    grace_seconds: float = RESTART_PENDING_GRACE_SECONDS,
) -> bool:
    """Apply the restart ownership policy to one persisted status record.

    The one policy every reader of the restart status applies. A live
    supervisor pid is the job while its recorded identity matches: its start
    token, or the create time a job a released build ran recorded. A record
    that cannot be verified -- no pid yet, no identity recorded, or none
    readable now -- owns the restart only until it is ``grace_seconds`` old.
    """

    try:
        state = RestartState(payload.get("state"))
    except (TypeError, ValueError):
        return False
    if state.retention != "seed":
        return False
    supervisor_pid = payload.get("supervisor_pid")
    if isinstance(supervisor_pid, int) and supervisor_pid > 0 and runtime_mod.pid_alive(supervisor_pid):
        start_token = payload.get("supervisor_start_token")
        started_at = payload.get("supervisor_started_at")
        if start_token is not None:
            current_start_token = runtime_mod.process_start_token(supervisor_pid)
            if current_start_token is not None:
                return current_start_token == start_token
        elif started_at is not None:
            # A job a released build ran recorded its create time instead.
            current_started_at = runtime_mod.process_create_time(supervisor_pid)
            if current_started_at is not None:
                return current_started_at == started_at
        # A record with no identity (from before identities, or written where
        # none could be read) and one whose identity cannot be read now cannot
        # tell the job from a reused PID, which must not block upgrades for the
        # lifetime of an unrelated process, so fall through to age.
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age <= grace_seconds


def _is_stable_launcher_path(launcher: Path) -> bool:
    if launcher.name.lower() not in {"vibe", "vibe.exe"}:
        return False
    # ``vibe_path`` has already been resolved to the command that launched this
    # installation. Its role, not the directory uv happened to use when it was
    # installed, makes it the stable activation point. The only unsafe shape is
    # the entry point inside the mutable uv tool environment itself.
    logical = os.path.normcase(os.path.abspath(os.path.expanduser(str(launcher))))
    atomic_root = os.path.normcase(os.path.abspath(os.path.expanduser(str(atomic_uv_install_root()))))
    uv_layout = logical.replace("\\", "/").lower()
    return "/uv/tools/" not in uv_layout and not Path(logical).is_relative_to(Path(atomic_root))


def launcher_is_current_process(launcher: Path | str) -> bool:
    """Whether this Windows process is holding the stable launcher open."""

    if os.name != "nt":
        return False
    target = os.path.normcase(os.path.realpath(os.path.expanduser(str(launcher))))
    # ``VIBE_CURRENT_EXECUTABLE`` is inherited by the long-lived Web process
    # from the CLI that started it. It identifies a PATH entry, not the image
    # currently holding the file open, so only argv[0] is authoritative here.
    if not sys.argv or not sys.argv[0]:
        return False
    current = os.path.expanduser(sys.argv[0])
    # uv's Windows console launcher strips .exe from argv[0]. Restore it before
    # realpath so Windows can expand 8.3 aliases of the *existing* executable.
    # Never rewrite a module/script entry point (python -m vibe, Web workers).
    if not os.path.splitext(current)[1]:
        current += ".exe"
    current = os.path.normcase(os.path.realpath(current))
    return current == target


def _staged_uv_environment(vibe_path: str | None) -> tuple[Path, Path, AtomicActivation | None]:
    generation = atomic_uv_install_root() / uuid4().hex
    # 3.0.13 only recognizes uv installs whose interpreter path contains
    # /uv/tools/. Generations must retain that released handoff contract so an
    # immutable 3.0.13 process can choose uv for its first product upgrade.
    tools_dir = generation / "uv" / "tools"
    bin_dir = generation / "bin"
    if not vibe_path:
        return tools_dir, bin_dir, None

    launcher = Path(vibe_path).expanduser()
    # Only replace a stable launcher link. A direct path into a virtualenv may
    # be the user's intentional installation and cannot be switched safely by
    # replacing the file the current process is executing.
    if not _is_stable_launcher_path(launcher):
        return tools_dir, bin_dir, None
    candidate = bin_dir / launcher.name
    return tools_dir, bin_dir, AtomicActivation(
        launcher=launcher,
        candidate_launcher=candidate,
        source_generation=_launcher_generation(launcher, atomic_uv_install_root()),
    )


def _candidate_python(candidate_launcher: Path) -> Path | None:
    roots = [candidate_launcher.parent]
    with contextlib.suppress(OSError, RuntimeError):
        resolved_parent = candidate_launcher.resolve().parent
        if resolved_parent not in roots:
            roots.append(resolved_parent)
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        generation = _generation_for_path(candidate_launcher, atomic_uv_install_root())
        if generation is not None:
            roots.extend((generation / "uv" / "tools", generation / "tools"))
    names = ("python.exe", "python3.exe", "python3", "python") if os.name == "nt" else ("python3", "python")
    for root in roots:
        for name in names:
            candidate = root / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        if root.name == "tools" and root.is_dir():
            for name in names:
                for candidate in sorted(root.rglob(name)):
                    if candidate.is_file() and os.access(candidate, os.X_OK):
                        return candidate
    return None


def _launcher_wait_pid(launcher: Path, cli_pid: int) -> int:
    """Wait for the Windows console trampoline, not only its Python child."""
    if os.name != "nt":
        return cli_pid
    import psutil

    try:
        parent = psutil.Process(cli_pid).parent()
        if parent is not None:
            image = os.path.normcase(os.path.realpath(parent.exe()))
            target = os.path.normcase(os.path.realpath(str(launcher)))
            if image == target:
                return parent.pid
    except (OSError, psutil.Error):
        # No verified trampoline: retain the existing Python-process wait. An
        # unavailable/foreign parent must never introduce an unrelated waiter.
        pass
    return cli_pid


def defer_upgrade_activation(
    activation: AtomicActivation,
    *,
    parent_pid: int,
    restart_required: bool = False,
    prepare_show_runtime: bool = False,
) -> subprocess.Popen:
    """Run activation after a Windows CLI process releases its launcher."""

    candidate_python = _candidate_python(activation.candidate_launcher)
    if candidate_python is None:
        raise RuntimeError(f"candidate Python missing beside {activation.candidate_launcher}")
    # uv's executable waits for its Python child before exiting. Waiting only
    # for os.getpid() leaves a race with that still-loaded parent executable.
    parent_pid = _launcher_wait_pid(activation.launcher, parent_pid)
    command = [
        str(candidate_python),
        "-c",
        "from vibe.cli import main; main()",
        "__activate-upgrade",
        "--parent-pid",
        str(parent_pid),
        "--launcher",
        str(activation.launcher),
        "--candidate",
        str(activation.candidate_launcher),
    ]
    if activation.source_generation is not None:
        command.extend(["--source-generation", str(activation.source_generation)])
    if restart_required:
        command.append("--restart")
    if prepare_show_runtime:
        command.append("--prepare-show-runtime")
    parent_started_at = runtime_mod.process_create_time(parent_pid)
    if parent_started_at is not None:
        command.extend(["--parent-started-at", str(parent_started_at)])
    log_path = config_paths.get_logs_dir() / f"upgrade-activation-{uuid4().hex}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _save_install_handoff(activation.candidate_launcher.with_name(".avibe-deferred-install.json"))
    with log_path.open("a", encoding="utf-8") as log:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **runtime_mod.isolated_subprocess_kwargs(console=False),
            close_fds=True,
            cwd=get_safe_cwd(),
            # Activation is Avibe's own work: it runs after this process exits,
            # under the installation's authority, not the caller's. Keep the
            # interpreter isolation this spawn already needs and drop the caller
            # hop on top of it, rather than changing what probes inherit.
            **runtime_mod._owned_python_options(command, runtime_mod.independent_process_env(isolated_probe_environment())),
        )
    # The parent still owns the install lock and is alive. Publish the helper's
    # PID before releasing that lock, including the interval where the helper
    # is waiting for this Windows CLI to release its executable.
    from vibe.install_generations import mark_install_generation

    try:
        mark_install_generation(activation.candidate_launcher, process.pid)
    except Exception:
        # The helper cannot activate while its parent is alive. This is still
        # pre-commit; the caller can safely discard the failed candidate.
        with contextlib.suppress(OSError):
            process.terminate()
        raise
    activation.committed = True
    setattr(process, "activation_log_path", log_path)
    return process


def get_deferred_activation_log_path(process: object) -> Path | None:
    """Return the existing log path used by a detached activation helper."""

    path = getattr(process, "activation_log_path", None)
    return path if isinstance(path, Path) else None


def get_cli_launcher_path(launcher: runtime_mod.ServiceLauncher) -> Path | None:
    """Find the CLI launcher next to a saved service interpreter."""

    names = ("vibe.exe", "vibe") if os.name == "nt" else ("vibe", "vibe.exe")
    python_path = Path(launcher.python).expanduser()
    root = atomic_uv_install_root()
    generation = _launcher_generation(python_path, root)
    if generation is not None:
        generation_bin = generation / "bin"
        for name in names:
            candidate = generation_bin / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        with contextlib.suppress(OSError):
            for name in names:
                candidate = next(generation.rglob(name), None)
                if candidate is not None and candidate.is_file() and os.access(candidate, os.X_OK):
                    return candidate

    python_bin = python_path.parent
    for name in names:
        candidate = python_bin / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _generation_for_path(path: Path, root: Path) -> Path | None:
    """Return the canonical generation containing a logical install path.

    The leaf may itself be a symlink, as uv-managed Python launchers commonly
    are. Walk its logical ancestors and resolve only the candidate generation
    directory so the shared interpreter target cannot erase generation
    ownership.
    """

    try:
        root = root.expanduser().resolve()
        expanded = path.expanduser()
    except (OSError, RuntimeError):
        return None
    ancestors = [expanded, *expanded.parents]
    try:
        resolved_path = expanded.resolve()
    except (OSError, RuntimeError):
        resolved_path = None
    if resolved_path is not None:
        ancestors.extend((resolved_path, *resolved_path.parents))
    for ancestor in dict.fromkeys(ancestors):
        try:
            resolved = ancestor.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved.parent == root:
            return resolved
    return None


def _generation_for_hardlink(launcher: Path, root: Path) -> Path | None:
    """Find an atomic generation sharing the stable launcher's inode."""

    if launcher.is_symlink() or not _is_stable_launcher_path(launcher):
        return None
    try:
        launcher_stat = launcher.stat()
        identity = (launcher_stat.st_dev, launcher_stat.st_ino)
    except OSError:
        return None
    try:
        root = root.expanduser().resolve()
        if not root.is_dir():
            return None
        generations = list(root.iterdir())
    except OSError:
        return None
    for generation in generations:
        candidate = generation / "bin" / launcher.name
        try:
            candidate_stat = candidate.stat()
            if generation.is_dir() and (candidate_stat.st_dev, candidate_stat.st_ino) == identity:
                # Directory aliases must use the collector's canonical identity.
                return _generation_for_path(generation, root)
        except OSError:
            continue
    return None


def _launcher_generation(launcher: Path, root: Path) -> Path | None:
    """Return the generation currently represented by a stable launcher."""

    root = root.expanduser().resolve()
    generation = _generation_for_path(launcher, root) or _generation_for_hardlink(launcher, root)
    if generation is not None:
        return generation
    if not _is_stable_launcher_path(launcher):
        return None
    marker = launcher.parent / f".{launcher.name}.avibe-generation"
    try:
        marked = Path(marker.read_text(encoding="utf-8").lstrip("\ufeff").strip())
    except (OSError, UnicodeError):
        return None
    generation = _generation_for_path(marked, root)
    if generation is None or not generation.is_dir():
        return None
    # A marker is necessary only for the cross-volume copy fallback. Treat it
    # as a hint and prove that it still describes the live launcher before use.
    # A managed launcher has its export's name (see ``managed_stable_launchers``).
    candidate = generation / "bin" / launcher.name
    try:
        # Read both files on every check. Marker validation is a safety
        # boundary, and stat-keyed filecmp caching could reuse a comparison
        # after a same-size/same-mtime copy fallback was replaced.
        return generation if launcher.read_bytes() == candidate.read_bytes() else None
    except OSError:
        return None


def _update_launcher_generation_marker(launcher: Path, target: Path, root: Path) -> None:
    """Record a copied launcher's generation without making cleanup mandatory."""

    marker = launcher.parent / f".{launcher.name}.avibe-generation"
    generation = _generation_for_path(target, root)
    if generation is None:
        with contextlib.suppress(OSError):
            marker.unlink()
        return
    replacement = marker.parent / f".{marker.name}.{uuid4().hex}.new"
    try:
        replacement.write_text(str(generation), encoding="utf-8")
        os.replace(replacement, marker)
    except OSError:
        with contextlib.suppress(OSError):
            replacement.unlink()
        logger.warning("failed to update launcher generation marker %s", marker, exc_info=True)


@dataclass(frozen=True)
class LauncherSelection:
    """A stable launcher and the managed generation it currently selects."""

    launcher: Path
    generation: Path
    version: str | None


def generation_version(generation: Path) -> str | None:
    """Return the Avibe version installed in one managed generation."""

    from importlib import metadata

    try:
        site_packages = [
            path
            for layout in ("uv/tools", "tools")
            for package in (PACKAGE_NAME, LEGACY_PACKAGE_NAME)
            for path in (
                *(generation / layout / package).glob("lib/python*/site-packages"),
                generation / layout / package / "Lib" / "site-packages",
            )
            if path.is_dir()
        ]
        # The legacy distribution is a shim beside the core package once the
        # rename shipped; the core package's version describes the code.
        for package in (PACKAGE_NAME, LEGACY_PACKAGE_NAME):
            for distribution in metadata.distributions(name=package, path=[str(path) for path in site_packages]):
                if distribution.version:
                    return distribution.version
    except (OSError, ValueError):
        # Unreadable or undecodable metadata is an unknown version, which never
        # fences start and never stops status or doctor from reporting it.
        pass
    return None


def _launcher_key(launcher: Path) -> str:
    """Identify a launcher file by its canonical directory, not its own target."""

    launcher = launcher.expanduser().absolute()
    return os.path.normcase(str(launcher.parent.resolve() / launcher.name))


def managed_stable_launchers(*launchers: str | os.PathLike[str] | None) -> list[tuple[Path, Path]]:
    """Return every discoverable stable launcher with the managed generation it selects.

    Candidates are the given launchers, the launcher this invocation ran
    through, then every PATH entry, uv's configured tool bin and the
    installers' fixed launcher locations. A launcher that
    resolves outside this install's generation root, or to anything there that
    retirement would not recognize as an Avibe installation, is not Avibe's to
    manage and is never returned.
    """

    from vibe.install_generations import _uv_installation

    root = atomic_uv_install_root().expanduser().resolve()
    exported: dict[Path, frozenset[str]] = {}
    names = ("vibe.exe",) if os.name == "nt" else ("vibe",)
    directories = [*os.get_exec_path(), os.environ.get("UV_TOOL_BIN_DIR", ""), *INSTALLER_LAUNCHER_DIRS]
    # An activation through an off-PATH launcher moves that launcher, so later
    # discovery must still see it beside any peer that could not move.
    invoked = get_running_vibe_path()
    candidates = [Path(launcher) for launcher in (*launchers, invoked) if launcher]
    candidates.extend(Path(directory) / name for directory in directories if directory for name in names)
    seen: set[str] = set()
    result: list[tuple[Path, Path]] = []
    for candidate in candidates:
        launcher = candidate.expanduser()
        if not launcher.is_absolute() or not _is_stable_launcher_path(launcher):
            continue
        try:
            key = _launcher_key(launcher)
            present = launcher.is_symlink() or launcher.exists()
        except (OSError, RuntimeError):
            continue
        if not present or key in seen:
            continue
        seen.add(key)
        generation = _launcher_generation(launcher, root)
        if generation is None:
            continue
        if generation not in exported:
            try:
                installation = _uv_installation(generation)
            except OSError:
                installation = None
            exported[generation] = frozenset(
                os.path.normcase(export.name) for export in (installation[1] if installation else ())
            )
        # Invariant: a managed launcher has the name of a launcher its install
        # exports, so ``generation/bin/<launcher name>`` is that export. The
        # copy-marker check and every move rely on it; any other name, such as
        # an extensionless alias of Windows' ``vibe.exe``, is not Avibe's.
        if os.path.normcase(launcher.name) in exported[generation]:
            result.append((launcher.absolute(), generation))
    return result


def stable_launcher_selections(*launchers: str | os.PathLike[str] | None) -> list[LauncherSelection]:
    """Describe every managed stable launcher with its generation's version."""

    versions: dict[Path, str | None] = {}
    selections: list[LauncherSelection] = []
    for launcher, generation in managed_stable_launchers(*launchers):
        if generation not in versions:
            versions[generation] = generation_version(generation)
        selections.append(LauncherSelection(launcher, generation, versions[generation]))
    return selections


def _generation_installed_at(generation: Path) -> float:
    """When uv installed a generation, from the receipt it writes for each install."""

    times = []
    for receipt in (*generation.glob("uv/tools/*/uv-receipt.toml"), *generation.glob("tools/*/uv-receipt.toml")):
        with contextlib.suppress(OSError):
            times.append(receipt.stat().st_mtime)
    return max(times, default=float("-inf"))


def _activation_rank(generation: Path, version: str | None) -> tuple:
    """Order installs so the last activated one ranks highest.

    The newest version wins, and a known version outranks an unknown one.
    Generations of the same version, such as a reinstall or integrity repair,
    rank by when uv installed them: activation always installs a fresh
    generation, so the most recent install of a version is the one activated.
    This is the only ordering behind both the repair target and the fence.
    """

    parsed = _parse_version(version) if version else None
    installed_at = _generation_installed_at(generation)
    return (0, installed_at) if parsed is None else (1, parsed, installed_at)


def top_ranked_selections(selections: list[LauncherSelection]) -> list[LauncherSelection]:
    """Return every launcher selecting an install at the highest ``_activation_rank``.

    More than one generation here is a tie: the evidence cannot say which
    install was activated last.
    """

    ranks: dict[Path, tuple] = {}
    for selection in selections:
        if selection.generation not in ranks:
            ranks[selection.generation] = _activation_rank(selection.generation, selection.version)
    if not ranks:
        return []
    top = max(ranks.values())
    return [selection for selection in selections if ranks[selection.generation] == top]


def newest_launcher_selection(selections: list[LauncherSelection]) -> LauncherSelection | None:
    """Return a launcher selecting the last activated install, or ``None`` when that is unknown.

    A tie between different generations is ambiguous, never settled by
    discovery order: the repair then has no target, and the fence and the
    service warning have no last activation to compare against.
    """

    top = top_ranked_selections(selections)
    return top[0] if len({selection.generation for selection in top}) == 1 else None


def current_generation() -> Path | None:
    """Return the managed generation this process runs from, if any."""

    root = atomic_uv_install_root()
    for path in (sys.executable, sys.prefix, __file__):
        generation = _generation_for_path(Path(path).absolute(), root)
        if generation is not None:
            return generation
    return None


def process_generation(pid: int | None) -> Path | None:
    """Return the managed generation another process runs from, if it can be read."""

    import psutil

    if not pid:
        return None
    try:
        process = psutil.Process(pid)
        values = [argument.strip('"') for argument in process.cmdline()]
        values.append(process.exe())
    except (psutil.Error, OSError):
        return None
    root = atomic_uv_install_root()
    for value in values:
        if value and Path(value).is_absolute():
            generation = _generation_for_path(Path(value), root)
            if generation is not None:
                return generation
    return None


@dataclass(frozen=True)
class GenerationDowngrade:
    """A generation older than the newest one a stable launcher selects."""

    generation: Path
    version: str
    activated: LauncherSelection

    def as_dict(self) -> dict[str, str | None]:
        return {
            "generation": str(self.generation),
            "version": self.version,
            "activated_generation": str(self.activated.generation),
            "activated_version": self.activated.version,
            "launcher": str(self.activated.launcher),
        }


def generation_downgrade(generation: Path | None) -> GenerationDowngrade | None:
    """Report whether a generation is older than the last activated one.

    Activation keeps every stable launcher on the generation it installs, so
    the highest ``_activation_rank`` any launcher selects is the last
    activation; an older install of the same version counts as well. A
    generation whose own version is unknown never counts as a downgrade, and
    neither does anything while the top rank is tied between installs.
    """

    if generation is None:
        return None
    version = generation_version(generation)
    if version is None or _parse_version(version) is None:
        return None
    newest = newest_launcher_selection(stable_launcher_selections())
    if newest is None or newest.generation == generation:
        return None
    if _activation_rank(newest.generation, newest.version) <= _activation_rank(generation, version):
        return None
    return GenerationDowngrade(generation, version, newest)


def atomic_activation_source_is_current(activation: AtomicActivation) -> bool:
    """Check that the stable launcher still points at the source we measured."""

    root = atomic_uv_install_root()
    current = _launcher_generation(activation.launcher, root)
    if activation.source_generation is None:
        return current is None
    source = _generation_for_path(activation.source_generation, root)
    if current is not None or source is not None:
        return current == source
    try:
        current_target = activation.launcher.resolve(strict=True)
        return os.path.samefile(current_target, activation.source_generation)
    except (OSError, RuntimeError, ValueError):
        return False


def activation_block_reason(activation: AtomicActivation) -> str | None:
    """Return why an activation cannot own the current install boundary."""

    if restart_is_pending():
        return "restart_pending"
    if not atomic_activation_source_is_current(activation):
        return "superseded"
    return None


def discard_atomic_uv_install_generation(path: Path | str) -> bool:
    """Remove one failed candidate generation without touching active installs."""

    root = atomic_uv_install_root().expanduser().resolve()
    generation = _generation_for_path(Path(path), root)
    if generation is None or not generation.is_dir():
        return False
    try:
        shutil.rmtree(generation)
    except OSError:
        logger.warning("failed to discard atomic Avibe install generation %s", generation, exc_info=True)
        return False
    return True


def verify_upgrade_candidate(activation: AtomicActivation) -> IntegrityResult:
    """Prove a staged tool is runnable and its package tree is complete."""

    candidate = activation.candidate_launcher
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return IntegrityResult(False, failures=(f"candidate launcher missing: {candidate}",))
    python = _candidate_python(candidate)
    if python is None:
        return IntegrityResult(False, failures=(f"candidate Python missing beside {candidate}",))
    result = verify_python_environment(python)
    if not result.ok:
        return result
    try:
        probe = run_isolated_probe([str(candidate), "--help"], timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return IntegrityResult(False, failures=(f"candidate launcher probe failed: {exc}",))
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip().splitlines()
        suffix = detail[-1] if detail else f"exit code {probe.returncode}"
        return IntegrityResult(False, failures=(f"candidate launcher probe failed: {suffix}",))
    return result


def _prepare_launcher_replacement(replacement: Path, target: Path) -> None:
    """Create a replacement launcher, using copy when links cannot cross volumes."""

    try:
        replacement.symlink_to(target)
        return
    except OSError:
        pass
    try:
        os.link(target, replacement)
        return
    except OSError:
        # A regular copy is the only portable option when the stable bin and
        # the runtime home are on different Windows volumes.
        shutil.copy2(target, replacement)


def _activation_failure_reason_code(exc: BaseException) -> str:
    """Classify a peer move failure without discarding its concrete cause."""

    if isinstance(exc, PermissionError) or getattr(exc, "errno", None) in {
        errno.EACCES,
        errno.EPERM,
    } or getattr(exc, "winerror", None) == 5:
        return "permission_denied"
    return "move_failed"


def activate_upgrade_candidate(activation: AtomicActivation) -> ActivationOutcome:
    """Atomically switch the stable launcher to a validated candidate."""

    # Runtime callers already own this lock; the lock is re-entrant so direct
    # activation and installer callers share the same collection boundary too.
    with atomic_upgrade_lock():
        return _activate_upgrade_candidate_locked(activation)


def _activate_upgrade_candidate_locked(activation: AtomicActivation) -> ActivationOutcome:
    from vibe.install_generations import (
        collect_install_generations,
        finish_install_generation,
    )

    result = verify_upgrade_candidate(activation)
    if not result.ok:
        raise RuntimeError(f"staged Avibe install failed integrity checks: {result.detail}")
    launcher = activation.launcher
    # Every other stable launcher already selecting a managed generation moves
    # with the invoked one, so no PATH lookup keeps an older build. Discover
    # them before the commit: once the primary launcher is replaced, nothing
    # here may raise and make the caller discard the activated candidate.
    primary = _launcher_key(launcher)
    peers = [(peer, selected) for peer, selected in managed_stable_launchers() if _launcher_key(peer) != primary]
    launcher.parent.mkdir(parents=True, exist_ok=True)
    replacement = launcher.parent / f".{launcher.name}.avibe-{uuid4().hex}.new"
    root = atomic_uv_install_root().expanduser().resolve()
    try:
        _prepare_launcher_replacement(replacement, activation.candidate_launcher)
        os.replace(replacement, launcher)
        activation.committed = True
    except Exception:
        with contextlib.suppress(OSError):
            replacement.unlink()
        raise
    _update_launcher_generation_marker(launcher, activation.candidate_launcher, root)
    # A peer left behind stays protected from collection and is reported by
    # `vibe doctor`; it must not undo the committed activation. A peer that
    # now follows the primary, such as an alias of it, keeps its shape.
    activated = _generation_for_path(activation.candidate_launcher, root)
    peer_failures: list[LauncherActivationFailure] = []
    for peer, selected in peers:
        if selected == activated:
            continue
        try:
            if not move_managed_launcher_locked(peer, selected, activation.candidate_launcher):
                if _launcher_generation(peer, root) == activated:
                    continue
                reason = "the launcher changed after discovery"
                peer_failures.append(
                    LauncherActivationFailure(peer, reason, "launcher_changed_after_discovery")
                )
                logger.warning("Could not move stable launcher %s: %s", peer, reason)
        except Exception as exc:
            reason = str(exc).strip() or type(exc).__name__
            peer_failures.append(
                LauncherActivationFailure(peer, reason, _activation_failure_reason_code(exc))
            )
            logger.warning("Could not move stable launcher %s to the activated generation", peer, exc_info=True)
    finish_install_generation(activation.candidate_launcher)
    collect_install_generations(launcher)
    return ActivationOutcome(launcher.absolute(), tuple(peer_failures))


def activate_installer_candidate(activation: AtomicActivation) -> ActivationOutcome:
    """Activate an installer candidate through the shared lifecycle owner."""

    with atomic_upgrade_lock():
        reason = activation_block_reason(activation)
        if reason == "restart_pending":
            raise RuntimeError("an Avibe restart is still in progress")
        if reason == "superseded":
            raise RuntimeError("the active Avibe generation changed while the installer was staging")
        return activate_upgrade_candidate(activation)


def activation_repair_command(launcher: str | os.PathLike[str]) -> str:
    """Return a shell-safe repair command rooted at the activated launcher."""

    full_path = os.path.abspath(os.path.expanduser(str(launcher)))
    command = [full_path, "doctor", "repair", "stable-launchers"]
    if os.name == "nt":
        powershell_path = full_path.replace("'", "''")
        return f"& '{powershell_path}' doctor repair stable-launchers"
    return shlex.join(command)


def format_activation_failures(outcome: ActivationOutcome, language: str = "en") -> str | None:
    """Render managed peer failures for a user-facing upgrade result."""

    if not outcome.peer_failures:
        return None
    from vibe.i18n import t

    repair_command = activation_repair_command(outcome.activated_launcher)
    repair_instruction_key = (
        "update.stableLauncherRepairPowerShellInstruction"
        if os.name == "nt"
        else "update.stableLauncherRepairInstruction"
    )
    repair_instruction = t(repair_instruction_key, language, repairCommand=repair_command)
    messages = []
    for failure in outcome.peer_failures:
        if failure.reason_code == "permission_denied":
            key = "update.stableLauncherActivationPermissionDenied"
        elif failure.reason_code == "launcher_changed_after_discovery":
            key = "update.stableLauncherActivationChanged"
        else:
            key = "update.stableLauncherActivationFailed"
        messages.append(
            t(
                key,
                language,
                launcher=str(failure.launcher),
                reason=failure.reason,
                repairCommand=repair_command,
                repairInstruction=repair_instruction,
            )
        )
    return "\n\n".join(messages)


def format_deferred_activation_log(log_path: Path | None, language: str = "en") -> str | None:
    """Explain where a deferred activation helper records its result."""

    if log_path is None:
        return None
    from vibe.i18n import t

    return t("update.deferredActivationLog", language, logPath=str(log_path))


def activate_launcher_target(launcher: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
    """Atomically point a stable launcher at an installed target."""

    with atomic_upgrade_lock():
        _activate_launcher_target_locked(launcher, target)


def move_managed_launcher_locked(launcher: Path, selected: Path, target: str | os.PathLike[str]) -> bool:
    """Repoint a stable launcher only while it still selects the generation it was found on.

    The upgrade lock serializes Avibe, not uv, other installers or an
    administrator. A launcher replaced since discovery is no longer Avibe's to
    move, so it is left as it is and reported as not moved.
    """

    if _launcher_generation(launcher, atomic_uv_install_root().expanduser().resolve()) != selected:
        return False
    _activate_launcher_target_locked(launcher, target)
    return True


def _activate_launcher_target_locked(launcher: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
    launcher_path = Path(launcher).expanduser()
    target_path = Path(target).expanduser()
    if not target_path.is_file() or not os.access(target_path, os.X_OK):
        raise RuntimeError(f"launcher target is not executable: {target_path}")
    launcher_path.parent.mkdir(parents=True, exist_ok=True)
    replacement = launcher_path.parent / f".{launcher_path.name}.avibe-{uuid4().hex}.new"
    try:
        _prepare_launcher_replacement(replacement, target_path)
        os.replace(replacement, launcher_path)
    except Exception:
        with contextlib.suppress(OSError):
            replacement.unlink()
        raise
    _update_launcher_generation_marker(launcher_path, target_path, atomic_uv_install_root().expanduser().resolve())


def is_desktop_managed_runtime(base_env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if base_env is None else base_env
    value = env.get(DESKTOP_MANAGED_RUNTIME_ENV, "")
    return value.strip().lower() in TRUTHY_ENV_VALUES


def get_launcher_bin_dir(command_path: str) -> str:
    current = os.path.abspath(os.path.expanduser(command_path))

    while os.path.islink(current):
        target = os.readlink(current)
        if not os.path.isabs(target):
            target = os.path.abspath(os.path.join(os.path.dirname(current), target))
        else:
            target = os.path.abspath(os.path.expanduser(target))

        if not os.path.islink(target):
            return str(Path(current).parent)

        current = target

    return str(Path(current).parent)


def get_known_uv_paths(base_env: Mapping[str, str] | None = None) -> list[str]:
    env = base_env or os.environ
    home = env.get("HOME")
    if home is not None:
        return [os.path.join(home, bin_dir, "uv") for bin_dir in UV_FALLBACK_BIN_DIRS]
    return [os.path.expanduser(f"~/{bin_dir}/uv") for bin_dir in UV_FALLBACK_BIN_DIRS]


def should_skip_show_runtime_prepare(base_env: Mapping[str, str] | None = None) -> bool:
    env = base_env or os.environ
    return env.get(SHOW_RUNTIME_SKIP_ENV, "").strip().lower() in TRUTHY_ENV_VALUES


def is_automatic_runtime_prepare(base_env: Mapping[str, str] | None = None) -> bool:
    env = base_env or os.environ
    return env.get(RUNTIME_PREPARE_AUTOMATIC_ENV, "").strip().lower() in TRUTHY_ENV_VALUES


def find_uv_binary(uv_path: str | None = None, base_env: Mapping[str, str] | None = None) -> str | None:
    env = base_env or os.environ
    search_path = env.get("PATH")

    resolved = resolve_command_path(uv_path, search_path=search_path)
    if is_usable_command_path(resolved):
        return resolved

    resolved = resolve_command_path("uv", search_path=search_path)
    if is_usable_command_path(resolved):
        return resolved

    for candidate in get_known_uv_paths(base_env=env):
        resolved = resolve_command_path(candidate, search_path=search_path)
        if is_usable_command_path(resolved):
            return resolved

    return None


def get_restart_command(
    *,
    vibe_path: str | None = None,
    python_executable: str | None = None,
    argv0: str | None = None,
    search_path: str | None = None,
) -> list[str]:
    resolved = get_running_vibe_path(vibe_path=vibe_path, argv0=argv0, search_path=search_path)
    if resolved:
        return [resolved]
    return [python_executable or sys.executable, "-c", "from vibe.cli import main; main()"]


def get_restart_invocation_command(
    *,
    vibe_path: str | None = None,
    python_executable: str | None = None,
    argv0: str | None = None,
    search_path: str | None = None,
) -> list[str]:
    return [
        *get_restart_command(
            vibe_path=vibe_path,
            python_executable=python_executable,
            argv0=argv0,
            search_path=search_path,
        ),
        "restart",
    ]


def _get_source_checkout_root() -> str | None:
    source_root = Path(__file__).resolve().parent.parent
    if not source_root.is_dir():
        return None
    if not (source_root / "pyproject.toml").is_file():
        return None
    if not (source_root / "vibe" / "__init__.py").is_file():
        return None
    return str(source_root)


def _normalize_pythonpath_entries(pythonpath: str) -> list[str]:
    normalized_entries: list[str] = []
    seen_entries: set[str] = set()

    for entry in pythonpath.split(os.pathsep):
        if not entry:
            continue
        normalized_entry = os.path.abspath(os.path.expanduser(entry))
        if normalized_entry in seen_entries:
            continue
        seen_entries.add(normalized_entry)
        normalized_entries.append(normalized_entry)

    return normalized_entries


def get_restart_environment(
    *,
    vibe_path: str | None = None,
    argv0: str | None = None,
    search_path: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    resolved = get_running_vibe_path(vibe_path=vibe_path, argv0=argv0, search_path=search_path)
    if resolved:
        return None

    source_root = _get_source_checkout_root()
    if not source_root:
        return None

    env = dict(base_env or os.environ)
    pythonpath = env.get("PYTHONPATH")
    if pythonpath:
        normalized_root = os.path.abspath(source_root)
        normalized_entries = _normalize_pythonpath_entries(pythonpath)
        if normalized_root not in normalized_entries:
            normalized_entries.insert(0, normalized_root)
        env["PYTHONPATH"] = os.pathsep.join(normalized_entries)
        return env

    env["PYTHONPATH"] = source_root
    return env


def get_restart_shell_command(
    *,
    vibe_path: str | None = None,
    python_executable: str | None = None,
    argv0: str | None = None,
    search_path: str | None = None,
) -> str:
    command = get_restart_invocation_command(
        vibe_path=vibe_path,
        python_executable=python_executable,
        argv0=argv0,
        search_path=search_path,
    )
    return shlex.join(command)


def get_update_metadata_url() -> str:
    return os.environ.get("AVIBE_UPDATE_METADATA_URL") or os.environ.get(
        "VIBE_UPDATE_METADATA_URL", DEFAULT_UPDATE_METADATA_URL
    )


def get_upgrade_package_spec() -> str:
    return os.environ.get("AVIBE_UPGRADE_PACKAGE_SPEC") or os.environ.get("VIBE_UPGRADE_PACKAGE_SPEC", PACKAGE_NAME)


def _normalize_release_parts(parts: tuple[int, ...]) -> tuple[int, ...]:
    normalized = list(parts)
    while len(normalized) > 1 and normalized[-1] == 0:
        normalized.pop()
    return tuple(normalized)


def _parse_version_parts(
    value: str,
) -> tuple[tuple[int, ...], tuple[int, int] | None, int | None, int | None] | None:
    """Split a version into (release, pre, post, dev).

    ``pre`` is ``(stage_order, num)`` for a/b/rc releases, else ``None``.
    ``post`` / ``dev`` are the numeric component, or ``None`` when absent.
    The local segment (``+...``) is matched but intentionally discarded: per
    PEP 440 it does not affect ordering.
    """
    match = _VERSION_RE.match(value)
    if not match:
        return None

    release = _normalize_release_parts(
        tuple(int(part) for part in match.group("release").split("."))
    )
    pre = None
    if match.group("pre"):
        pre = (_PRE_ORDER[match.group("pre").lower()], int(match.group("pre_num") or "0"))
    post = int(match.group("post_num") or "0") if match.group("post") else None
    dev = int(match.group("dev_num") or "0") if match.group("dev") else None
    return (release, pre, post, dev)


def _version_key(
    parts: tuple[tuple[int, ...], tuple[int, int] | None, int | None, int | None],
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    """Build a totally-ordered, all-int comparison key (PEP 440 ordering).

    Bands are plain int tuples so they never compare a number against a tuple.
    Within a release: ``X.devN`` < ``Xa/b/rcN`` < ``X`` (final) < ``X.postN``,
    and a trailing ``.devN`` sorts before the same version without it.
    """
    release, pre, post, dev = parts
    if pre is None and post is None and dev is not None:
        pre_band: tuple[int, ...] = (0,)  # bare X.devN sorts before any pre/final of X
    elif pre is None:
        pre_band = (2,)  # final (or post-only) sorts after pre-releases
    else:
        pre_band = (1, pre[0], pre[1])
    post_band = (0,) if post is None else (1, post)
    dev_band = (1,) if dev is None else (0, dev)  # a dev release sorts before the non-dev
    return (release, pre_band, post_band, dev_band)


def _parse_version(
    value: str,
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], tuple[int, ...]] | None:
    parts = _parse_version_parts(value)
    return None if parts is None else _version_key(parts)


def _is_prerelease_version(value: str) -> bool:
    parts = _parse_version_parts(value)
    if parts is None:
        return False
    _release, pre, _post, dev = parts
    return pre is not None or dev is not None


def _is_yanked_release(files: object) -> bool:
    if not isinstance(files, list) or not files:
        return False
    yanked_flags = [bool(item.get("yanked")) for item in files if isinstance(item, dict)]
    return bool(yanked_flags) and all(yanked_flags)


def release_index_notifications(index: Mapping[str, object]) -> dict[str, bool]:
    """Each version the release index lists, and whether it is silent.

    A silent release carries ``update_notification: "none"`` (docs/release.md);
    the index lists a release only once its assets are mirrored.
    """

    if index.get("schema_version") != 1 or index.get("repository") != RELEASE_INDEX_REPOSITORY:
        return {}
    releases = index.get("releases")
    listed: dict[str, bool] = {}
    for release in releases if isinstance(releases, list) else []:
        if not isinstance(release, Mapping):
            continue
        tag = str(release.get("tag") or "")
        version = tag.removeprefix("gh-v") if tag.startswith("gh-v") else tag.removeprefix("v")
        listed[version] = release.get("update_notification") == "none"
    return listed


def select_latest_update_version(
    metadata: Mapping[str, object],
    current_version: str,
    *,
    sees: Callable[[str], bool] = lambda _version: True,
) -> str:
    allow_prereleases = _is_prerelease_version(current_version)
    releases = metadata.get("releases")

    candidates: list[tuple[object, str]] = []
    if isinstance(releases, Mapping):
        for version_str, files in releases.items():
            if not isinstance(version_str, str):
                continue
            parsed = _parse_version(version_str)
            if parsed is None:
                continue
            if not allow_prereleases and _is_prerelease_version(version_str):
                continue
            if _is_yanked_release(files) or not sees(version_str):
                continue
            candidates.append((parsed, version_str))

    if candidates:
        candidates.sort(key=lambda item: item[0])
        return candidates[-1][1]

    latest = str((metadata.get("info") or {}).get("version") or "")
    if latest and sees(latest) and (allow_prereleases or not _is_prerelease_version(latest)):
        return latest
    return ""


def has_newer_version(candidate: str, current: str) -> bool:
    if not candidate or candidate == current:
        return False

    latest_parsed = _parse_version(candidate)
    current_parsed = _parse_version(current)
    if latest_parsed is not None and current_parsed is not None:
        return latest_parsed > current_parsed

    # Fallback for strings the parser cannot handle: compare the leading
    # integer of each of the first three dotted components. Stop at the first
    # component without a leading digit so we never silently drop a position
    # (e.g. treating "3.0.4rc4" as [3, 0] and ranking it below "3.0.3").
    def _loose_parts(text: str) -> list[int]:
        parts: list[int] = []
        for chunk in text.split(".")[:3]:
            digits = re.match(r"\d+", chunk)
            if not digits:
                break
            parts.append(int(digits.group()))
        return parts

    try:
        return _loose_parts(candidate) > _loose_parts(current)
    except (ValueError, AttributeError):
        return candidate != current


def get_release_index_url() -> str:
    return os.environ.get("AVIBE_RELEASE_INDEX_URL", DEFAULT_RELEASE_INDEX_URL)


def _read_release_index(raw: bytes) -> object:
    """The release index from our mirror: signed, and never older than the last one read here.

    Without the second check an old list with a true signature could hide a
    release, or offer one that was taken back. An index named by this process's
    own environment is a developer's and is taken as it is.
    """

    if get_release_index_url() != DEFAULT_RELEASE_INDEX_URL:
        return json.loads(raw)
    from vibe.release_dependencies import signed_releases

    index = signed_releases(raw)
    age = [index["keys_version"], index["sequence"]]
    path = config_paths.get_state_dir() / "release-list.json"
    try:
        seen = json.loads(read_snapshot(path, encoding="utf-8"))["age"]
        older = age < seen
    except (OSError, ValueError, KeyError, TypeError):
        seen, older = None, False
    if older:
        raise ValueError("the release list is older than the last one read")
    if age != seen:
        try:
            write_atomic(path, json.dumps({"age": age}))
        except OSError as exc:
            logger.warning("Could not remember the release list, so an older one would be accepted: %s", exc)
    return index


def prerelease_updates_enabled() -> bool:
    """The instance's ``update.prereleases`` setting; off when unreadable.

    Read from the raw config file, like the update checker's hot reload, so an
    unrelated broken section cannot change which releases are offered.
    """

    try:
        data = json.loads(read_snapshot(config_paths.get_config_path(), encoding="utf-8"))
    except (OSError, ValueError):
        return False
    update = data.get("update") if isinstance(data, dict) else None
    return isinstance(update, dict) and update.get("prereleases") is True


def select_latest_prerelease(
    index: Mapping[str, object],
    index_url: str,
    *,
    sees: Callable[[str], bool] = lambda _version: True,
) -> tuple[str, str] | None:
    """The newest release candidate ``sees`` admits with a mirrored core wheel, and its install spec.

    The spec pins the wheel's mirrored URL and SHA-256 from the signed index, so
    pip and uv verify the bytes they install.
    """

    if index.get("schema_version") != 1 or index.get("repository") != RELEASE_INDEX_REPOSITORY:
        return None
    releases = index.get("releases")
    if not isinstance(releases, list):
        return None
    wheel_prefix = canonicalize_name(PACKAGE_NAME).replace("-", "_")
    best: tuple[object, str, str] | None = None
    for release in releases:
        if not isinstance(release, Mapping) or release.get("prerelease") is not True:
            continue
        match = _PRERELEASE_TAG_RE.fullmatch(str(release.get("tag") or ""))
        parsed = _parse_version(match["version"]) if match else None
        if parsed is None or (best is not None and parsed <= best[0]):
            continue
        if not sees(match["version"]):
            continue
        version = match["version"]
        wheel = f"{wheel_prefix}-{version}-py3-none-any.whl"
        assets = release.get("assets")
        asset = next(
            (
                item
                for item in (assets if isinstance(assets, list) else [])
                if isinstance(item, Mapping) and item.get("name") == wheel
            ),
            None,
        )
        digest = str(asset.get("sha256") or "") if asset else ""
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            continue
        url = urllib.parse.urljoin(index_url, f"../releases/{urllib.parse.quote(release['tag'])}/{wheel}")
        best = (parsed, version, f"{PACKAGE_NAME} @ {url}#sha256={digest}")
    return None if best is None else (best[1], best[2])


# Unprompted version reads (every open page polls them) reuse recent release-index
# and package-metadata reads; failed reads are retried sooner. After the fresh TTL
# expires, valid payloads are served immediately within a bounded stale window while
# a single background refresh updates the cache. Explicit checks always read afresh.
_RELEASE_INDEX_TTL_SECONDS = (300.0, 60.0)
_UPDATE_METADATA_TTL_SECONDS = (300.0, 60.0)
_REMOTE_FEED_STALE_WINDOW_SECONDS = 3600.0
_REMOTE_FEED_CACHE_MAX_ENTRIES = 16


@dataclass(frozen=True)
class _CachedFeedError:
    """Immutable error record so cached/in-flight failures never share mutable tracebacks."""

    message: str


_CachedFeedValue = Mapping[str, object] | _CachedFeedError | Exception
_release_index_reads: dict[str, tuple[float, _CachedFeedValue]] = {}
_update_metadata_reads: dict[str, tuple[float, _CachedFeedValue]] = {}


@dataclass
class _InFlightFeedRead:
    event: threading.Event = field(default_factory=threading.Event)
    value: Mapping[str, object] | None = None
    error: _CachedFeedError | None = None


_remote_feed_lock = threading.Lock()
_remote_feed_inflight: dict[tuple[str, str], _InFlightFeedRead] = {}
_remote_feed_written_seq: dict[tuple[str, str], int] = {}
_remote_feed_retry_after: dict[tuple[str, str], tuple[float, float]] = {}
_remote_feed_seq = 0


def _store_remote_feed(
    cache_name: str,
    cache: dict[str, tuple[float, _CachedFeedValue]],
    url: str,
    seq: int,
    expires: float,
    value: _CachedFeedValue,
    *,
    written_seq: dict[tuple[str, str], int] | None = None,
    retry_after: dict[tuple[str, str], tuple[float, float]] | None = None,
) -> bool:
    """Record a feed result unless a newer fetch already populated ``url``."""
    seq_map = _remote_feed_written_seq if written_seq is None else written_seq
    retry_map = _remote_feed_retry_after if retry_after is None else retry_after
    key = (cache_name, url)
    if url in cache and seq < seq_map.get(key, 0):
        return False
    cache.pop(url, None)
    cache[url] = (expires, value)
    seq_map[key] = seq
    retry_map.pop(key, None)
    if len(cache) > _REMOTE_FEED_CACHE_MAX_ENTRIES:
        now = time.monotonic()
        expired = [
            k
            for k, (exp, val) in cache.items()
            if k != url
            and now >= (exp + _REMOTE_FEED_STALE_WINDOW_SECONDS if isinstance(val, Mapping) else exp)
        ]
        for k in expired:
            cache.pop(k, None)
            seq_map.pop((cache_name, k), None)
            retry_map.pop((cache_name, k), None)
        while len(cache) > _REMOTE_FEED_CACHE_MAX_ENTRIES:
            oldest = next(iter(cache))
            cache.pop(oldest, None)
            seq_map.pop((cache_name, oldest), None)
            retry_map.pop((cache_name, oldest), None)
    return True


def _complete_remote_feed_fetch(
    cache_name: str,
    url: str,
    *,
    cache: dict[str, tuple[float, _CachedFeedValue]],
    ttls: tuple[float, float],
    invalid_message: str,
    read: Callable[[bytes], object],
    seq: int,
    own_flight: _InFlightFeedRead,
    inflight: dict[tuple[str, str], _InFlightFeedRead],
    written_seq: dict[tuple[str, str], int],
    retry_after: dict[tuple[str, str], tuple[float, float]],
    background: bool = False,
    warmup: bool = False,
) -> Mapping[str, object] | None:
    flight_key = (cache_name, url)
    result: Mapping[str, object] | None = None
    caught: BaseException | None = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": PACKAGE_NAME})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = read(resp.read())
        if not isinstance(payload, Mapping):
            raise ValueError(invalid_message)
        result = payload
    except BaseException as exc:
        caught = exc
        if not background:
            raise
        if isinstance(exc, Exception):
            logger.debug("Background %s refresh failed for %s: %s", cache_name, url, exc)
        else:
            raise
    finally:
        with _remote_feed_lock:
            try:
                if caught is None:
                    assert result is not None
                    own_flight.value = result
                    _store_remote_feed(
                        cache_name,
                        cache,
                        url,
                        seq,
                        time.monotonic() + ttls[0],
                        result,
                        written_seq=written_seq,
                        retry_after=retry_after,
                    )
                else:
                    if isinstance(caught, Exception):
                        now = time.monotonic()
                        error_record = _CachedFeedError(str(caught))
                        own_flight.error = error_record
                        if background:
                            existing = cache.get(url)
                            if (
                                existing is not None
                                and isinstance(existing[1], Mapping)
                                and now < existing[0] + _REMOTE_FEED_STALE_WINDOW_SECONDS
                                and seq >= written_seq.get(flight_key, 0)
                            ):
                                # Preserve the valid stale entry within its bounded window and
                                # avoid hammering the failing upstream until error TTL elapses.
                                retry_after[flight_key] = (existing[0], now + ttls[1])
                            else:
                                _store_remote_feed(
                                    cache_name,
                                    cache,
                                    url,
                                    seq,
                                    now + ttls[1],
                                    error_record,
                                    written_seq=written_seq,
                                    retry_after=retry_after,
                                )
                        # A speculative failure wakes any current waiters with the
                        # real error but must not negative-cache the next page read.
                        elif not warmup:
                            _store_remote_feed(
                                cache_name,
                                cache,
                                url,
                                seq,
                                now + ttls[1],
                                error_record,
                                written_seq=written_seq,
                                retry_after=retry_after,
                            )
                    else:
                        own_flight.error = _CachedFeedError(str(caught) or type(caught).__name__)
            finally:
                if inflight.get(flight_key) is own_flight:
                    inflight.pop(flight_key, None)
                own_flight.event.set()
    return result


def _fetch_remote_feed(
    cache_name: str,
    url: str,
    *,
    cache: dict[str, tuple[float, _CachedFeedValue]],
    ttls: tuple[float, float],
    invalid_message: str,
    read: Callable[[bytes], object] = json.loads,
    cached: bool = False,
    warmup: bool = False,
) -> Mapping[str, object]:
    global _remote_feed_seq

    flight_key = (cache_name, url)
    wait_for: _InFlightFeedRead | None = None
    own_flight: _InFlightFeedRead | None = None
    stale_value: Mapping[str, object] | None = None
    seq = 0

    with _remote_feed_lock:
        inflight = _remote_feed_inflight
        written_seq = _remote_feed_written_seq
        retry_after = _remote_feed_retry_after
        if cached:
            expires, kept = cache.get(url, (0.0, None))
            if kept is not None:
                now = time.monotonic()
                if now < expires:
                    if isinstance(kept, _CachedFeedError):
                        raise RuntimeError(kept.message)
                    if isinstance(kept, Exception):
                        raise RuntimeError(str(kept))
                    return kept
                if isinstance(kept, Mapping) and now < expires + _REMOTE_FEED_STALE_WINDOW_SECONDS:
                    stale_value = kept
                    backoff = retry_after.get(flight_key)
                    in_backoff = backoff is not None and backoff[0] == expires and now < backoff[1]
                    if flight_key not in inflight and not in_backoff:
                        _remote_feed_seq += 1
                        seq = _remote_feed_seq
                        own_flight = _InFlightFeedRead()
                        inflight[flight_key] = own_flight
            if stale_value is None:
                wait_for = inflight.get(flight_key)
        if stale_value is None and wait_for is None:
            _remote_feed_seq += 1
            seq = _remote_feed_seq
            own_flight = _InFlightFeedRead()
            inflight[flight_key] = own_flight

    if stale_value is not None:
        if own_flight is not None:
            try:
                threading.Thread(
                    target=_complete_remote_feed_fetch,
                    args=(cache_name, url),
                    kwargs={
                        "cache": cache,
                        "ttls": ttls,
                        "invalid_message": invalid_message,
                        "read": read,
                        "seq": seq,
                        "own_flight": own_flight,
                        "inflight": inflight,
                        "written_seq": written_seq,
                        "retry_after": retry_after,
                        "background": True,
                    },
                    name=f"avibe-feed-refresh-{cache_name}",
                    daemon=True,
                ).start()
            except Exception as exc:
                with _remote_feed_lock:
                    own_flight.error = _CachedFeedError(str(exc) or type(exc).__name__)
                    if inflight.get(flight_key) is own_flight:
                        inflight.pop(flight_key, None)
                    own_flight.event.set()
                logger.debug("Failed to start background %s refresh for %s: %s", cache_name, url, exc)
        return stale_value

    if wait_for is not None:
        wait_for.event.wait()
        if wait_for.error is not None:
            raise RuntimeError(wait_for.error.message)
        assert wait_for.value is not None
        return wait_for.value

    assert own_flight is not None
    result = _complete_remote_feed_fetch(
        cache_name,
        url,
        cache=cache,
        ttls=ttls,
        invalid_message=invalid_message,
        read=read,
        seq=seq,
        own_flight=own_flight,
        inflight=inflight,
        written_seq=written_seq,
        retry_after=retry_after,
        background=False,
        warmup=warmup,
    )
    assert result is not None
    return result


def _fetch_release_index(*, cached: bool = False, warmup: bool = False) -> tuple[Mapping[str, object], str]:
    url = get_release_index_url()
    index = _fetch_remote_feed(
        "release_index",
        url,
        cache=_release_index_reads,
        ttls=_RELEASE_INDEX_TTL_SECONDS,
        invalid_message="invalid release index",
        read=_read_release_index,
        cached=cached,
        warmup=warmup,
    )
    return index, url


def _fetch_update_metadata(*, cached: bool = False, warmup: bool = False) -> Mapping[str, object]:
    url = get_update_metadata_url()
    return _fetch_remote_feed(
        "update_metadata",
        url,
        cache=_update_metadata_reads,
        ttls=_UPDATE_METADATA_TTL_SECONDS,
        invalid_message="invalid update metadata",
        cached=cached,
        warmup=warmup,
    )


def warm_version_feeds() -> None:
    """Prime the two standalone package feeds without blocking the UI listener.

    Use the same cached reads as the page: a racing poll joins either flight,
    and a later explicit check takes precedence over a slow startup result.
    """
    from vibe.build_identity import BUILD_METADATA_PATH_ENV

    # Desktop owns its own updates. A metadata path marks a source deployment
    # even if the file is unreadable; do not open it on the event loop.
    if is_desktop_managed_runtime() or os.environ.get(BUILD_METADATA_PATH_ENV, "").strip():
        return

    def warm(fetch):
        try:
            fetch(cached=True, warmup=True)
        except Exception:
            logger.debug("Startup version feed unavailable", exc_info=True)

    for fetch in (_fetch_release_index, _fetch_update_metadata):
        try:
            threading.Thread(
                target=warm, args=(fetch,), name=f"avibe-feed-refresh-{fetch.__name__}", daemon=True,
            ).start()
        except Exception:
            logger.debug("Could not start version feed warm-up", exc_info=True)


def _should_overlap_version_feeds(*, listed_only: bool) -> bool:
    if not listed_only:
        return True
    index_url = get_release_index_url()
    metadata_url = get_update_metadata_url()
    with _remote_feed_lock:
        now = time.monotonic()

        def _needs_blocking(cache: dict[str, tuple[float, _CachedFeedValue]], url: str) -> bool:
            expires, kept = cache.get(url, (0.0, None))
            if kept is None:
                return True
            if now < expires:
                return False
            return not (isinstance(kept, Mapping) and now < expires + _REMOTE_FEED_STALE_WINDOW_SECONDS)

        if not (
            _needs_blocking(_release_index_reads, index_url)
            and _needs_blocking(_update_metadata_reads, metadata_url)
        ):
            return False
        both_inflight = (
            ("release_index", index_url) in _remote_feed_inflight
            and ("update_metadata", metadata_url) in _remote_feed_inflight
        )
        return not both_inflight


def get_latest_version_info(
    current_version: str,
    *,
    prereleases: bool = False,
    announced_only: bool = False,
    listed_only: bool = False,
) -> dict:
    """The newest release to offer: stable from PyPI, plus release candidates when opted in.

    An offered release candidate also carries ``package_spec``, the requirement
    that installs it. Turning pre-releases off never offers a downgrade: an
    older stable release is not newer than the running candidate.

    ``announced_only`` is automatic discovery: it skips every release the
    release index marks silent and reports ``announced``, whether the index
    lists the offer without the marker. An offer the index does not (yet) list
    is unclassified; the automatic caller reads its notes before acting.
    ``listed_only`` (with ``announced_only``) is an unprompted read: it offers
    only releases the index lists as announced, and nothing while the index
    cannot be read; it reuses recent release-index and package-metadata reads.
    ``previews_unread`` is set when release candidates were asked for, nothing
    else is newer, and the release index could not be read.
    """

    result = {"current": current_version, "latest": None, "has_update": False, "error": None}

    index: Mapping[str, object] | None = None
    index_url = ""
    need_index = prereleases or announced_only
    data: Mapping[str, object] | None = None
    metadata_error: Exception | None = None

    if need_index and _should_overlap_version_feeds(listed_only=listed_only):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="avibe-version-fetch") as pool:
            index_future = pool.submit(_fetch_release_index, cached=listed_only)
            try:
                data = _fetch_update_metadata(cached=listed_only)
            except Exception as e:
                metadata_error = e
            try:
                index, index_url = index_future.result()
            except Exception as exc:
                # Checks keep offering stable releases when the release index is unreachable;
                # unprompted reads (polled by every open page) offer nothing and log quietly.
                (logger.debug if listed_only else logger.warning)("Release index check failed: %s", exc)
    else:
        if need_index:
            try:
                index, index_url = _fetch_release_index(cached=listed_only)
            except Exception as exc:
                # Checks keep offering stable releases when the release index is unreachable;
                # unprompted reads (polled by every open page) offer nothing and log quietly.
                (logger.debug if listed_only else logger.warning)("Release index check failed: %s", exc)
        try:
            data = _fetch_update_metadata(cached=listed_only)
        except Exception as e:
            metadata_error = e

    if metadata_error is not None:
        result["error"] = str(metadata_error)
        return result
    assert data is not None

    listed = release_index_notifications(index) if index is not None else {}

    def sees(version: str) -> bool:
        silent = listed.get(version)
        if listed_only and silent is None:
            return False
        return not (announced_only and silent)

    try:
        latest = select_latest_update_version(data, current_version, sees=sees)
        result["latest"] = latest

        if latest and latest != current_version:
            result["has_update"] = has_newer_version(latest, current_version)
    except Exception as e:
        result["error"] = str(e)
        return result

    if prereleases and index is not None:
        candidate = select_latest_prerelease(index, index_url, sees=sees)
        if candidate and (not result["latest"] or has_newer_version(candidate[0], result["latest"])):
            result["latest"], result["package_spec"] = candidate
            result["has_update"] = has_newer_version(candidate[0], current_version)

    if prereleases and index is None and not result["has_update"]:
        # Only the stable releases were looked at: that is not "nothing newer".
        result["previews_unread"] = True

    if announced_only:
        result["announced"] = listed.get(str(result["latest"] or "")) is False
    return result


def exact_release_spec(version: str) -> str:
    """The requirement that installs exactly ``version``, never a newer release.

    A release candidate installs its mirrored wheel from the release index;
    a stable release pins the package, once the package index shows it
    published and not yanked (a pin would install a yanked release). A
    configured custom package spec cannot carry a pin and is returned as it
    is. Raises ``LookupError`` when the release is not available, and other
    errors when an index cannot be read.
    """

    if _parse_version(version) is None:
        raise LookupError(f"{version!r} is not a release version")
    if _PRERELEASE_TAG_RE.fullmatch(f"gh-v{version}"):
        index, index_url = _fetch_release_index()
        candidate = select_latest_prerelease(index, index_url, sees=lambda listed: listed == version)
        if candidate is None:
            raise LookupError(f"release candidate {version} is not in the release index")
        return candidate[1]
    package_spec = get_upgrade_package_spec()
    if package_spec != PACKAGE_NAME:
        return package_spec
    req = urllib.request.Request(get_update_metadata_url(), headers={"User-Agent": PACKAGE_NAME})
    with urllib.request.urlopen(req, timeout=10) as resp:
        releases = json.loads(resp.read().decode("utf-8")).get("releases")
    files = releases.get(version) if isinstance(releases, Mapping) else None
    if files is None or _is_yanked_release(files):
        raise LookupError(f"release {version} is not available")
    return pinned_package_spec(version, package_name=PACKAGE_NAME)


def is_uv_tool_install(python_executable: str | None = None) -> bool:
    executable = (python_executable or sys.executable or "").replace("\\", "/")
    if "/uv/tools/" in executable:
        return True
    try:
        logical = Path(os.path.abspath(os.path.expanduser(executable)))
        logical_root = Path(os.path.abspath(os.path.expanduser(str(atomic_uv_install_root()))))
        if logical.is_relative_to(logical_root):
            return True
        if _launcher_generation(logical, logical_root) is not None:
            return True
        # A logical path may contain a symlinked parent. Resolving is only the
        # fallback: uv's tool Python is itself commonly a symlink to a shared
        # interpreter outside the generation.
        return logical.resolve().is_relative_to(logical_root.resolve())
    except (OSError, ValueError, RuntimeError):
        return False


def is_legacy_uv_tool_install(python_executable: str | None = None) -> bool:
    executable = (python_executable or sys.executable or "").replace("\\", "/")
    return f"/uv/tools/{LEGACY_PACKAGE_NAME}/" in executable


def _distributions_providing_this_package() -> list[str]:
    """Installed core providers, excluding the retained legacy companion.

    Its manifest shared the vibe namespace, but never described core code.
    Read distribution metadata only; do not load or modify that package.
    """

    try:
        from importlib.metadata import packages_distributions
    except ImportError:  # pragma: no cover - importlib.metadata ships with 3.10+
        return []
    try:
        return sorted(
            {
                name
                for name in packages_distributions().get(__name__.split(".")[0], [])
                if canonicalize_name(name) != "avibe-memory"
            }
        )
    except Exception:  # pragma: no cover - a broken environment answers nothing
        logger.debug("Failed to read installed distribution metadata", exc_info=True)
        return []


def _providers_recording_a_published_release() -> list[tuple[str, str]]:
    """Every distribution providing this package, with the release it records.

    Local-version recordings are dropped rather than reported. They identify
    a source tree rather than a public release, so they can neither confirm nor
    contradict a released one. Public dev versions can be published just like
    other prereleases. An environment that answers nothing at all --
    no provider, unreadable metadata, nothing published -- comes back empty. Both
    callers read empty as "no evidence", never as evidence of disagreement.
    """

    distributions = _distributions_providing_this_package()
    if not distributions:
        return []
    try:
        from importlib.metadata import version as distribution_version

        recorded = [(name, distribution_version(name)) for name in distributions]
    except Exception:  # pragma: no cover - a broken environment answers nothing
        logger.debug("Failed to read the installed distribution version", exc_info=True)
        return []
    return [(name, version) for name, version in recorded if _names_a_published_release(version)]


def _providers_describing_running_code() -> list[str]:
    """Return providers whose recorded release matches the running code.

    Multiple providers can remain after the `vibe-remote` to `avibe-os` rename.
    Comparing every published record prevents a forward install from becoming a
    silent no-op when stale metadata claims the requested release is present.
    """

    from vibe import __version__

    return [
        name
        for name, recorded in _providers_recording_a_published_release()
        if recorded == __version__
    ]


def installed_metadata_describes_running_code() -> bool:
    """Whether every published provider record matches the running files.

    pip trusts installed metadata when deciding whether an upgrade has work to
    do. A mismatch therefore forces the forward reinstall. Unknown source or
    editable layouts remain unforced because they provide no reliable published
    version to compare.
    """

    from vibe import __version__

    if not _names_a_published_release(__version__):
        return True

    published = _providers_recording_a_published_release()
    if not published:
        return True
    # Metadata describes the code only if EVERY provider recording a published
    # release records this one; a single dissenter is a distribution pip would
    # read as already satisfied.
    return len(_providers_describing_running_code()) == len(published)


def get_current_vibe_bin_dir(vibe_path: str | None = None) -> str | None:
    current_vibe = get_running_vibe_path(vibe_path=vibe_path)
    if not current_vibe:
        return None

    return get_launcher_bin_dir(current_vibe)


def get_current_uv_tool_dir(python_executable: str | None = None) -> str | None:
    """Return the logical uv tool root containing the running interpreter."""

    executable = Path(python_executable or sys.executable).expanduser().absolute()
    for parent in executable.parents:
        if parent.name == "tools" and parent.parent.name == "uv":
            return str(parent)
    return None


def _names_a_published_release(version: str) -> bool:
    """Whether the version alone can identify a release for an index install.

    Public dev versions are supported by the official release producer too.
    Only local labels identify source builds; a dev suffix is not provenance.
    Eligibility does not prove availability: exact repair preflights must still
    resolve the selected core artifact before installation.

    Asking the property instead of listing the strings is what stops the next
    unlisted shape from costing the same attempt. Unparseable reads as
    unpublished for the same reason: a version this codebase cannot even order is
    not one it should pin an install to.
    """

    match = _VERSION_RE.match(version)
    if match is None:
        return False
    return not match.group("local")


def pinned_package_spec(version: str | None, *, package_name: str) -> str:
    if not version:
        return package_name
    if _BARE_PACKAGE_NAME_RE.fullmatch(package_name) is None:
        raise ValueError("The configured upgrade package spec cannot carry a version pin")
    return f"{package_name}=={version}"


def _uv_managed_python_minor(python_executable: str, uv_binary: str, env: Mapping[str, str]) -> str | None:
    """The uv request for the minor version of a tool interpreter uv manages.

    A tool environment records its base interpreter as ``home`` in
    ``pyvenv.cfg``. Only an interpreter inside uv's own Python directory is
    uv's to upgrade; a system Python, or a standalone build another tool keeps
    elsewhere, is left as it is.
    """

    try:
        config = (Path(python_executable).parent.parent / "pyvenv.cfg").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    home = ""
    for line in config.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "home":
            home = value.strip()
            break
    if not home:
        return None
    try:
        located = subprocess.run(
            [uv_binary, "python", "dir"],
            env=dict(env),
            capture_output=True,
            text=True,
            cwd=get_safe_cwd(),
            timeout=UV_PYTHON_DIR_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Keeping the installed Python patch: cannot locate uv's Python directory: %s", exc)
        return None
    if located.returncode != 0 or not located.stdout.strip():
        logger.warning(
            "Keeping the installed Python patch: uv python dir exited %s: %s",
            located.returncode,
            (located.stderr or "").strip(),
        )
        return None
    try:
        # The first component names the installation, whether ``home`` is it
        # (Windows) or its bin (POSIX), and whether reached through uv's minor
        # link or a patch directory.
        installation = Path(home).resolve().relative_to(Path(located.stdout.strip()).resolve()).parts
    except (OSError, RuntimeError, ValueError):
        return None
    match = _UV_MANAGED_CPYTHON_DIR_RE.fullmatch(installation[0]) if installation else None
    return f"cpython-{match['minor']}-{match['platform']}" if match else None


def build_upgrade_plan(
    *,
    python_executable: str | None = None,
    uv_path: str | None = None,
    vibe_path: str | None = None,
    base_env: dict[str, str] | None = None,
    version: str | None = None,
    target_version: str | None = None,
    package_name: str | None = None,
    package_spec: str | None = None,
    core_spec: str | None = None,
) -> UpgradePlan:
    """How to install avibe: the newest release, or `version` exactly."""

    executable = python_executable or sys.executable
    # Explicit target specs belong to the selected interpreter, not the caller.
    package_spec = (
        (
            core_spec
            or pinned_package_spec(
                version,
                package_name=package_name or PACKAGE_NAME,
            )
        )
        if version
        else (package_spec or get_upgrade_package_spec())
    )
    uv_binary = find_uv_binary(uv_path=uv_path, base_env=base_env)
    if is_uv_tool_install(executable) and uv_binary:
        env = dict(base_env or os.environ)
        preflight_error = None
        # Exact repairs can recreate the whole uv environment too. Stage them
        # just like forward upgrades while the service/UI still use the old one.
        tool_dir, bin_dir, atomic = _staged_uv_environment(vibe_path)
        if atomic is None:
            preflight_error = "Cannot atomically upgrade uv installation: stable vibe launcher is unavailable"
        else:
            env["UV_TOOL_DIR"] = str(tool_dir)
            env["UV_TOOL_BIN_DIR"] = str(bin_dir)
        command = [uv_binary, "tool", "install", package_spec]
        if windows_native_arm64():
            # The staged environment is new, so uv would pick a native arm64
            # interpreter again; keep the x64 one install.ps1 chose.
            command += ["--python", WINDOWS_ARM64_UV_PYTHON]
            python_minor = WINDOWS_ARM64_UV_PYTHON
        else:
            # Keep the supported floor without pinning a minor: the target
            # release may need a newer Python than the running generation.
            command += ["--python", ">=3.10"]
            python_minor = _uv_managed_python_minor(executable, uv_binary, env)
        python_upgrade_command = (
            [uv_binary, "python", "install", "--upgrade", "--no-bin", "--no-registry", python_minor]
            if python_minor
            else None
        )
        if not version:
            command.append("--upgrade")
        if version or package_spec != PACKAGE_NAME or is_legacy_uv_tool_install(executable):
            command.append("--force")
        preflight_command = None
        return UpgradePlan(
            command=command,
            env=env,
            method="uv",
            preflight_command=preflight_command,
            activation=atomic,
            preflight_error=preflight_error,
            python_upgrade_command=python_upgrade_command,
            release_spec_index=3,
        )

    command = [executable, "-m", "pip", "install"]
    if not version:
        command.append("--upgrade")
    # Exact repairs reinstall even when metadata already matches. Forward
    # installs force only when metadata disagrees with the running files.
    if version or not installed_metadata_describes_running_code():
        command.append("--force-reinstall")
    release_spec_index = len(command)
    command.append(package_spec)
    preflight_command = None
    # A forward core-only install needs a single resolver pass. Exact repairs
    # retain their availability check before changing the installed version.
    preflight_fallback_command = None
    if version:
        preflight_command = [
            executable,
            "-m",
            "pip",
            "download",
            "--dest",
            PIP_DOWNLOAD_DEST_PLACEHOLDER,
        ]
        preflight_command.extend(["--no-deps", package_spec])
    return UpgradePlan(
        command=command,
        env=dict(base_env or os.environ),
        method="pip",
        preflight_command=preflight_command,
        preflight_fallback_command=preflight_fallback_command,
        release_spec_index=release_spec_index,
    )

def get_safe_cwd() -> str:
    """Return a stable, existing absolute directory for subprocess cwd.

    The vibe service process cwd may be inside the uv tool venv directory,
    which uv deletes and recreates during upgrade.  Using the home directory
    avoids 'Current directory does not exist' errors.  Falls back to the
    system temp directory or ``/`` when HOME is unset or invalid.
    """
    for candidate in (os.path.expanduser("~"), tempfile.gettempdir(), "/"):
        if os.path.isabs(candidate) and os.path.isdir(candidate):
            return candidate
    return "/"
