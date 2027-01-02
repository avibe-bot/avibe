"""Retire recognized, idle uv installations. Live process references only veto deletion."""

from __future__ import annotations

from collections.abc import Iterable
import json
import logging
import ntpath
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
import unicodedata

import psutil
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

try:
    import tomllib
except ImportError:  # Python 3.10; already a project dependency.
    import tomli as tomllib

from config import paths
from config.atomic_io import read_snapshot, write_atomic
from storage.lock import MigrationLockTimeout

logger = logging.getLogger(__name__)
# On Windows we skip open_files() and scan exe, cwd and cmdline (~1-2s per pass).
_PROCESS_SCAN_SECONDS = 10 if os.name == "nt" else 5
_MAX_RETIREMENTS = 16
_WINDOWS_MAX_RETIREMENTS = 2
_WINDOWS_SYSTEM_PIDS = frozenset({0, 4})
_WINDOWS_WATCHED_EXECUTABLES = re.compile(
    r"^(?:pythonw?(?:\d+(?:\.\d+)*)?|node|vibe|cloudflared)(?:\.exe)?$",
    re.IGNORECASE,
)
INSTALLER_PID = ".avibe-installing"


def _uv_installation(generation: Path) -> tuple[Path, set[Path]] | None:
    """Recognize released Avibe tool layouts without trusting directory names."""
    environments = [
        generation / layout / package
        for layout in ("tools", "uv/tools")
        for package in ("avibe-os", "vibe-remote")
        if (generation / layout / package).is_dir()
    ]
    if len(environments) != 1:
        return None
    environment = environments[0]
    if environment.resolve() != environment:
        return None
    layout_root = environment.relative_to(generation).parts[0]
    if any(
        child.name not in {layout_root, "bin", INSTALLER_PID}
        for child in generation.iterdir()
    ):
        return None
    if any(
        child != environment and (
            child.name not in {".lock", ".gitignore", "CACHEDIR.TAG"}
            or not child.is_file() or child.is_symlink()
        )
        for child in environment.parent.iterdir()
    ):
        return None
    if layout_root == "uv" and any(
        child.name != "tools" for child in environment.parent.parent.iterdir()
    ):
        return None
    if (
        not (environment / "pyvenv.cfg").is_file()
        or (environment / "pyvenv.cfg").is_symlink()
        or (environment / "uv-receipt.toml").is_symlink()
    ):
        return None
    try:
        with (environment / "uv-receipt.toml").open("rb") as stream:
            tool = tomllib.load(stream)["tool"]
        requirement = tool["requirements"][0]
        name = requirement["name"] if isinstance(requirement, dict) else Requirement(requirement).name
        if canonicalize_name(name) != environment.name:
            return None
        exports: set[Path] = set()
        for entry in tool["entrypoints"]:
            if entry["name"].lower() not in {"vibe", "vibe.exe"}:
                return None
            exported = Path(entry["install-path"])
            if (
                exported.is_absolute()
                # uv records the logical name without Windows' EXE_SUFFIX.
                and (entry["name"].lower(), exported.name.lower()) in {
                    ("vibe", "vibe"), ("vibe", "vibe.exe"), ("vibe.exe", "vibe.exe"),
                }
                and exported.parent.resolve() == generation / "bin"
            ):
                exports.add(exported)
            else:
                return None
        if not exports:
            return None
        export_names = {export.name for export in exports}
        # A partial retirement may already have removed bin or a symlink's
        # destination. Existing extra files/directories are never our payload.
        bin_dir = generation / "bin"
        if bin_dir.exists() and any(
            child.name not in export_names or child.is_dir()
            for child in bin_dir.iterdir()
        ):
            return None
        return environment, exports
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        # Unknown/incomplete artifacts do not become deletion targets.
        return None


def _retire_installation(generation: Path, environment: Path) -> None:
    """Keep uv's ownership evidence until all sizeable content has been removed.

    Windows may reject deletion of a loaded DLL midway through rmtree. Removing
    the receipt first would leave a full, permanently unrecognizable environment.
    Do not rename/adopt tombstones by name or invent another receipt owner.
    """
    evidence = {environment / "pyvenv.cfg", environment / "uv-receipt.toml"}

    def remove_content(directory: Path) -> None:
        for child in directory.iterdir():
            if child in evidence:
                continue
            if child.is_symlink() or not child.is_dir():
                child.unlink()
            elif child == environment or child in environment.parents:
                remove_content(child)
            else:
                shutil.rmtree(child)

    remove_content(generation)
    # Only the two small proof files and their empty parents remain. A failure
    # here can leave a few bytes, not an unidentifiable full Python environment.
    for proof in evidence:
        proof.unlink()
    directory = environment
    while directory != generation:
        directory.rmdir()
        directory = directory.parent
    generation.rmdir()


def mark_install_generation(candidate: Path, pid: int) -> None:
    """Protect staging before publication; callers hold the install lock."""
    from vibe import upgrade

    generation = upgrade._generation_for_path(candidate, upgrade.atomic_uv_install_root())
    if generation is None or pid <= 0:
        raise ValueError("cannot establish staged installation ownership")
    generation.mkdir(parents=True, exist_ok=True)
    write_atomic(generation / INSTALLER_PID, str(pid))


def finish_install_generation(candidate: Path) -> None:
    """Withdraw staging after activation without invalidating its commit."""
    from vibe import upgrade

    try:
        generation = upgrade._generation_for_path(candidate, upgrade.atomic_uv_install_root())
        if generation is not None:
            (generation / INSTALLER_PID).unlink(missing_ok=True)
    except Exception:
        logger.warning("Activated installation retained its staging marker", exc_info=True)


def _installer_is_live(generation: Path) -> bool:
    marker = generation / INSTALLER_PID
    try:
        pid = int(read_snapshot(marker, encoding="utf-8-sig").strip())
        created = marker.stat().st_mtime
    except FileNotFoundError:
        # Released shell installers encoded their own $$ before staging.
        # This only protects a handoff; it NEVER establishes deletion ownership.
        legacy = re.fullmatch(r"(\d+)-(\d+)-\d+", generation.name)
        if legacy is None:
            return False
        created, pid = int(legacy[1]), int(legacy[2])
    if pid <= 0:
        raise ValueError("invalid installer PID")
    try:
        process = psutil.Process(pid)
        return (
            process.status() != psutil.STATUS_ZOMBIE
            and int(process.create_time()) <= int(created)
        )
    except psutil.NoSuchProcess:
        return False


def _invocation_paths() -> set[Path]:
    # Keep logical sys.executable as well as the actual module location: uv's
    # Python symlink may resolve to a shared interpreter outside its environment.
    return {Path(sys.executable).absolute(), Path(sys.prefix).absolute(), Path(__file__).absolute()}


def _runtime_pids() -> set[int]:
    from vibe import runtime

    pids: set[int] = set()
    for pid_path in (paths.get_runtime_pid_path(), paths.get_runtime_ui_pid_path()):
        try:
            pid = int(read_snapshot(pid_path, encoding="utf-8").strip())
        except FileNotFoundError:
            continue
        if pid <= 0:
            raise ValueError("invalid official runtime PID")
        pids.add(pid)
    try:
        status = json.loads(read_snapshot(paths.get_runtime_status_path(), encoding="utf-8"))
    except FileNotFoundError:
        status = {}
    if not isinstance(status, dict):
        raise ValueError("official runtime status could not be read")
    for key in ("service_pid", "ui_pid"):
        pid = status.get(key)
        if pid is not None:
            if type(pid) is not int or pid <= 0:
                raise ValueError("invalid official status PID")
            pids.add(pid)
    available, owner = runtime.service_instance_lock_available()
    if not available:
        if not owner:
            raise ValueError("official service lock owner could not be identified")
        pids.add(owner)
    return pids


def _runtime_paths() -> set[Path]:
    """Keep the stricter identity checks for the official service/UI records."""
    from vibe import upgrade

    root = upgrade.atomic_uv_install_root().expanduser().resolve()
    result: set[Path] = set()
    for pid in _runtime_pids():
        try:
            process = psutil.Process(pid)
            if process.status() == psutil.STATUS_ZOMBIE:
                continue
            argv = [argument.strip('"') for argument in process.cmdline()]
            executable = process.exe()
            if not argv or not Path(argv[0]).is_absolute() or not Path(executable).is_absolute():
                raise ValueError("official runtime interpreter could not be identified")
            process_paths = {Path(executable)}
            process_paths.update(Path(value) for value in argv if value and Path(value).is_absolute())
            if sys.platform == "win32" and not any(
                upgrade._generation_for_path(path, root) is not None for path in process_paths
            ):
                # Windows venv redirectors spawn a base-Python child. The UI's
                # -c command may need its parent to identify the environment.
                # Losing that parent is not proof the official child has exited.
                try:
                    parent = process.parent()
                    parent_executable = parent.exe() if parent is not None else ""
                except psutil.NoSuchProcess:
                    parent_executable = ""
                if not parent_executable:
                    if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                        continue
                    raise ValueError("live official runtime lost its redirector")
                if not Path(parent_executable).is_absolute():
                    raise ValueError("official runtime redirector could not be identified")
                process_paths.add(Path(parent_executable))
            result.update(process_paths)
        except psutil.NoSuchProcess:
            continue
        # Access denial or an unknown official launch shape defers this pass.
    return result


def _path_key(value: str) -> str:
    if sys.platform == "win32":
        normalized = value.replace("\\", "/")
        if normalized.startswith("//?/UNC/") or normalized.startswith("//?/unc/"):
            normalized = "//" + normalized[8:]
        elif normalized.startswith("//?/"):
            normalized = normalized[4:]
        return normalized.casefold()
    if sys.platform == "darwin":
        return unicodedata.normalize("NFC", value).casefold()
    return value


def _connector_pids() -> set[int]:
    """Read the active, staging and draining records without importing the UI/API."""
    path = paths.get_runtime_remote_access_pid_path()
    pids: set[int] = set()
    for record in (path, path.with_name("remote-access-cloudflared-candidate.pid")):
        try:
            pids.add(int(read_snapshot(record, encoding="utf-8")))
        except FileNotFoundError:
            pass
    try:
        state = json.loads(read_snapshot(path.with_suffix(".json"), encoding="utf-8"))
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        raise ValueError("invalid connector state")
    if state.get("pid") is not None:
        pids.add(state["pid"])
    for key in ("active", "candidate", "draining"):
        if state.get(key) is not None:
            pids.add(state[key]["pid"])
    if any(type(pid) is not int or pid <= 0 for pid in pids):
        raise ValueError("invalid connector PID")
    return pids


class _UnverifiedHelper(ValueError):
    """Safe to log: only the registered PID and fixed identity predicate labels."""


def _is_cloudflared_name(value: str) -> bool:
    return ntpath.basename(value.strip("\"'")).casefold() in {"cloudflared", "cloudflared.exe"}


def _executable_absent(path: str) -> bool:
    """Confirm absence via lstat; propagate permission or I/O errors so pruning defers."""
    if not os.path.isabs(path):
        return False
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


def _inspect_process(process: psutil.Process, *, registered: bool, connector: bool) -> tuple[str, str, list[str], list]:
    """Require complete evidence for our helpers, retain all visible paths otherwise."""
    from vibe import runtime

    def read(field):
        try:
            return field()
        except (psutil.AccessDenied, PermissionError):
            logger.debug("Process path field inaccessible during install collection")
            return None

    cwd = read(process.cwd)
    exe = read(process.exe)
    raw_argv = read(process.cmdline)
    argv = raw_argv or []
    # psutil==7.2.2 Process.open_files() can deadlock Windows processes via
    # TerminateThread (psutil#1967/#2894) and reports 0 generation hits on
    # Windows (loaded .exe/.pyd are sections, not file handles).
    files = [] if os.name == "nt" else read(process.open_files)
    if os.name == "nt":
        if exe is None and process.pid not in _WINDOWS_SYSTEM_PIDS:
            raise PermissionError("process executable inaccessible")
        if raw_argv is None and exe and _WINDOWS_WATCHED_EXECUTABLES.fullmatch(ntpath.basename(exe)):
            raise PermissionError("watched process arguments inaccessible")
    tunnel = any(_is_cloudflared_name(value) for value in (exe or "", *argv[:1]))
    if connector and not tunnel:
        command = ["tunnel", "--metrics"]
        # A shebang shifts the connector command by one. A filename alone could be an editor argument.
        wrapped = argv[2:4] == command and _is_cloudflared_name(argv[1])
        if argv[1:3] != command and not wrapped:
            raise _UnverifiedHelper(f"registered connector pid={process.pid} failed exe/cmdline identity")
    entry = runtime._service_entry_arg_from_argv(argv)
    modules = {module for arg, module in zip(argv, argv[1:]) if arg == "-m"}
    script = ntpath.basename(entry).casefold() if entry else None
    runtime_entry = (
        runtime._is_ui_server_argv(argv)
        or script == "service_main.py"
        or modules.intersection({"vibe.service_main", "vibe.ui_server"})
        or (registered and (script == "main.py" or "main" in modules))
    )
    if registered and not runtime_entry:
        raise _UnverifiedHelper(f"registered service/UI pid={process.pid} failed cmdline identity")
    # log_sink has no PID file: the pipe outlives its launching process. One whose own
    # tree an earlier version already deleted has no executable path left on macOS;
    # its working directory and arguments still count.
    sink = "vibe.log_sink" in modules
    gone = sink and exe == "" and _executable_absent(argv[0])
    if connector or tunnel or runtime_entry or sink:
        if not cwd or not (exe or gone) or not argv or files is None or not process.is_running():
            raise PermissionError("incomplete Avibe process evidence")
    return cwd or "", exe or "", argv, files or []


def _live_paths(
    by_path: dict[str, set],
    all_candidates: set,
    cancel_event: threading.Event | None = None,
) -> set:
    """Snapshot references, not names or ancestry: detached helpers outlive parents.

    Match logical as well as physical installation paths. Never resolve arbitrary
    argv against the filesystem (network paths, uv links to a shared Python),
    log process data, or carry a partial negative result into retirement.
    """
    deadline = time.monotonic() + _PROCESS_SCAN_SECONDS
    # Match a whole component (generation names may contain spaces), including
    # paths embedded in --option=, quoted commands and -c arguments.
    # A delimiter can itself be part of another generation's name.
    keys = sorted(by_path, key=len, reverse=True)
    pattern = re.compile(r"(?:" + "|".join(map(re.escape, keys)) + r''')(?=\Z|[/\s"'=:;,)])''')
    kept: set = set()

    def inspect(value: str) -> None:
        for match in pattern.finditer(_path_key(value)):
            kept.update(by_path[match.group()])

    # process_iter caches Process.exe across exec and PID reuse. Use fresh
    # objects without invalidating other controller users' psutil caches.
    official, connectors = _runtime_pids(), _connector_pids()
    pids = set(psutil.pids())
    if os.getpid() not in pids:
        raise RuntimeError("incomplete process list")
    # The activating CLI has already checked and consumed --source-generation.
    # This last argument is a compare-and-swap witness, not a dependency. Its
    # Windows launcher/venv redirectors relay the exact same arguments.
    activation = sys.argv[-6:]
    witnesses: set[int] = set()
    if len(activation) == 6 and activation[::2] == ["--launcher", "--candidate", "--source-generation"]:
        witnesses.add(os.getpid())
        if os.name == "nt":
            witnesses.update(parent.pid for parent in psutil.Process().parents())
    anchors = official | connectors
    for pid in (*anchors, *(pids - anchors)):
        if cancel_event is not None and cancel_event.is_set():
            return all_candidates  # Never authorize deletion from a partial scan.
        if time.monotonic() >= deadline:
            raise TimeoutError("process scan budget exhausted")
        try:
            try:
                process = psutil.Process(pid)
            except (psutil.AccessDenied, PermissionError):
                if pid in anchors or (os.name == "nt" and pid not in _WINDOWS_SYSTEM_PIDS):
                    raise
                logger.debug("Unregistered process inaccessible during install collection")
                continue
            try:
                if process.status() == psutil.STATUS_ZOMBIE:
                    continue
            except (psutil.AccessDenied, PermissionError):
                if pid in anchors or (os.name == "nt" and pid not in _WINDOWS_SYSTEM_PIDS):
                    raise
            cwd, exe, argv, files = _inspect_process(process, registered=pid in official, connector=pid in connectors)
            inspect(cwd)
            inspect(exe)
            if pid in witnesses and argv[-6:] == activation:
                argv = argv[:-1]
            for arg in argv:
                inspect(arg)
                path = arg.partition("=")[2] if arg.startswith("-") and "=" in arg else arg
                inspect(os.path.normpath(os.path.join(cwd, path.strip("\"'"))))
            for opened in files:
                inspect(opened.path)
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
    if (official, connectors) != (_runtime_pids(), _connector_pids()):
        raise RuntimeError("runtime ownership changed during process scan")
    if time.monotonic() >= deadline:
        raise TimeoutError("process scan budget exhausted")
    return kept


def _live_generations(
    root: Path, candidates: set[Path], cancel_event: threading.Event | None = None,
) -> set[Path]:
    from vibe import upgrade

    roots = {root, upgrade.atomic_uv_install_root().expanduser().absolute()}
    # Config may already have resolved a symlinked custom or migrated home.
    for home in (os.environ.get(paths.AVIBE_HOME_ENV), Path.home() / paths.LEGACY_HOME_DIRNAME):
        if home:
            roots.add(Path(home).expanduser().absolute() / "runtime" / "install-generations")
    by_path: dict[str, set[Path]] = {}
    for generation in candidates:
        for base in roots:
            by_path.setdefault(_path_key(str(base / generation.name)).rstrip("/"), set()).add(generation)
    return _live_paths(by_path, candidates, cancel_event)


def live_runtime_trees(candidates: Iterable[str | Path]) -> list[str]:
    """Return candidate Desktop runtime trees still referenced by a living process.

    Reuses the CLI's `#5874` process-scan rule verbatim (exe, cwd, argv
    including relative args resolved against cwd, and Unix open_files). Raises
    on any incomplete, unreadable, or timed-out scan so callers fail closed.
    """
    raw_candidates = [str(candidate) for candidate in candidates if str(candidate)]
    if not raw_candidates:
        return []
    by_path: dict[str, set[str]] = {}
    for raw in raw_candidates:
        variants = {raw}
        try:
            variants.add(str(Path(raw).resolve()))
        except OSError:
            pass
        for variant in variants:
            key = _path_key(variant).rstrip("/")
            if key:
                by_path.setdefault(key, set()).add(raw)
    if not by_path:
        return []
    kept = _live_paths(by_path, set(raw_candidates))
    return [raw for raw in raw_candidates if raw in kept]


def _restart_is_unsettled() -> bool:
    from vibe import upgrade

    path = upgrade.runtime_mod.get_restart_status_path()
    try:
        payload = json.loads(read_snapshot(path, encoding="utf-8"))
    except FileNotFoundError:
        return False
    if not isinstance(payload, dict):
        return True
    try:
        state = upgrade.RestartState(payload.get("state"))
    except (ValueError, TypeError):
        return True
    if state is upgrade.RestartState.UNKNOWN or upgrade.restart_record_is_pending(payload, path):
        return True
    if state is not upgrade.RestartState.SUCCEEDED:
        return False
    try:
        followup = json.loads(read_snapshot(paths.get_runtime_dir() / "pending_restart.json", encoding="utf-8"))
    except FileNotFoundError:
        return False
    if not isinstance(followup, dict):
        return True
    job_id = followup.get("restart_job_id")
    if job_id and job_id != payload.get("job_id"):
        return False
    # Success is written before the supervisor consumes its follow-up. Reuse
    # the existing process identity/seed grace policy for that unfinished tail,
    # without letting failed, superseded or abandoned markers veto forever.
    # A released unscoped marker is consumable by any successful supervisor.
    return upgrade.restart_record_is_pending(
        {**payload, "state": upgrade.RestartState.RUNNING.value}, path,
    )


def _launcher_targets(
    launcher: Path, root: Path, managed: dict[Path, tuple[Path, set[Path]]],
) -> set[Path]:
    from vibe import upgrade

    generation = upgrade._launcher_generation(launcher, root)
    if generation is not None:
        if generation not in managed:
            # An in-root wrapper can depend on another generation. Neither the
            # primary command nor PATH may authorize deleting that dependency.
            raise ValueError("selected in-root installation could not be recognized")
        return {generation}
    if launcher.is_symlink():
        # An outside alias proves nothing about which managed generation the
        # normal command selects. Wait for a managed activation instead.
        return set()
    current_bytes = launcher.read_bytes()
    return {
        generation for generation, (_, exports) in managed.items()
        if any(exported.is_file() and exported.read_bytes() == current_bytes for exported in exports)
    }


def _settled_generations(root: Path, selected: Path | None) -> list[Path]:
    if _restart_is_unsettled():
        logger.info("Install generation collection deferred: restart in progress")
        return []
    generations = [
        path for path in root.iterdir()
        if not path.is_symlink() and path.is_dir() and path.resolve().parent == root
    ]
    # An explicit marker always counts. Only the legacy PID encoded in
    # the selected directory name stops mattering on publication.
    if any(
        (generation != selected or (generation / INSTALLER_PID).exists())
        and _installer_is_live(generation)
        for generation in generations
    ):
        logger.info("Install generation collection deferred: installer handoff")
        return []
    return generations


def collect_install_generations(
    launcher: str | Path | None = None, *, cancel_event: threading.Event | None = None,
) -> list[Path]:
    """Best-effort retirement at activation, successful startup and idle sweeps."""
    from vibe import upgrade

    try:
        if cancel_event is not None and cancel_event.is_set():
            return []
        root = upgrade.atomic_uv_install_root().expanduser().resolve()
        if not root.is_dir():
            return []
        selected = str(launcher) if launcher is not None else upgrade.get_running_vibe_path()
        if not selected or not upgrade._is_stable_launcher_path(Path(selected)):
            return []
        launcher_path = Path(selected).expanduser().absolute()
        if not launcher_path.is_file():
            return []
        # Same lock/path as installation, but optional maintenance must not make
        # startup wait behind a long package download.
        with upgrade.atomic_upgrade_lock(timeout_seconds=0):
            selected_generation = upgrade._launcher_generation(launcher_path, root)
            generations = _settled_generations(root, selected_generation)
            if not generations:
                return []
            managed = {
                generation: installation for generation in generations
                if (installation := _uv_installation(generation)) is not None
            }
            logger.info(
                "Install generation retention: %d managed, %d unrecognized retained",
                len(managed), len(generations) - len(managed),
            )
            if not managed:
                return []
            kept = _launcher_targets(launcher_path, root, managed)
            if not kept:
                logger.info("Install generation collection deferred: unknown launcher target")
                return []
            # Invoking an explicit alias is not permission to break the command
            # selected by PATH, or a stable launcher activation could not move.
            # These are the fixed launcher locations, not an alias registry or
            # filesystem scan. Only confirmed managed targets add protection;
            # an unrelated command or a dangling link cannot veto retirement.
            path_command = shutil.which("vibe")
            others = {Path(path_command).absolute()} if path_command else set()
            others.update(peer for peer, _generation in upgrade.managed_stable_launchers())
            for other in others - {launcher_path}:
                if other.exists():
                    kept.update(_launcher_targets(other, root, managed))
            references = _invocation_paths() | _runtime_paths()
            kept.update(
                generation for path in references
                if (generation := upgrade._generation_for_path(path, root)) is not None
            )
            candidates = managed.keys() - kept
            if not candidates:
                return []
            try:
                kept.update(_live_generations(root, candidates, cancel_event))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, _UnverifiedHelper) else type(exc).__name__
                logger.warning("Install generation collection deferred: process scan (%s)", reason)
                return []
            # Shell staging can start outside the install lock while we scan.
            idle = candidates - kept
            if not idle or set(_settled_generations(root, selected_generation)) != set(generations):
                return []
            removed = []
            # Finish any deletion already in progress, but don't start another
            # on shutdown. Cap Windows at 2 per pass (each ~10k-file generation
            # takes seconds to unlink) so activation never appears hung.
            limit = _WINDOWS_MAX_RETIREMENTS if (cancel_event is not None or os.name == "nt") else _MAX_RETIREMENTS
            for generation in sorted(idle)[:limit]:
                if cancel_event is not None and cancel_event.is_set():
                    break
                try:
                    _retire_installation(generation, managed[generation][0])
                    removed.append(generation)
                except OSError:
                    logger.warning("Could not retire installation %s", generation, exc_info=True)
            if removed:
                logger.info("Collected %d retired install generations", len(removed))
            return removed
    except MigrationLockTimeout:
        # Ordinary while an update runs, and no news for whoever types `vibe start` beside it.
        logger.info("Install generation collection deferred: an installation is under way")
        return []
    except Exception:
        # This includes inspection failures.
        # It must never escape to activation callers that discard a failed target.
        logger.warning("Install generation collection deferred", exc_info=True)
        return []
