from __future__ import annotations

import argparse
import contextlib
import logging
import math
import os
import platform
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, NamedTuple

import psutil

from config import paths
from config.atomic_io import read_snapshot
from core.process_isolation import isolated_subprocess_kwargs
from vibe import internal_client, macos_session_diagnostics, runtime
from vibe.desktop_runtime import (
    DESKTOP_APP_BUNDLE_DIR_ENV,
    DESKTOP_BACKENDS_ROOT_ENV,
    DESKTOP_NODE_BIN_ENV,
    DESKTOP_NPM_CLI_ENV,
    DESKTOP_RUNTIME_ID_ENV,
    DESKTOP_RUNTIME_ROOT_ENV,
    DESKTOP_SHELL_ENV,
    desktop_caller_provenance,
    desktop_runtime_id,
    is_desktop_trampoline,
    is_private_desktop_runtime_path,
)
from vibe.launcher_path import cache_running_vibe_path, get_running_vibe_path
from vibe.program_layer_switch import ProgramSwitch
from vibe.upgrade import (
    DESKTOP_MANAGED_RUNTIME_ENV,
    RUNTIME_PREPARE_AUTOMATIC_ENV,
    RestartState,
    _generation_for_path,
    _launcher_generation,
    atomic_upgrade_lock,
    atomic_uv_install_root,
    get_restart_command,
    get_restart_environment,
    get_safe_cwd,
    install_restart_result,
    is_desktop_managed_runtime,
    record_install_restart_locked,
    restart_record_is_pending,
    upgrade_result,
)


logger = logging.getLogger(__name__)
_RESTART_LOG_RETENTION = 10
_SERVICE_LOCK_RELEASE_TIMEOUT_SECONDS = 30.0
_SERVICE_LOCK_RELEASE_POLL_INTERVAL_SECONDS = 0.025
# The engine is about 54 MB: enough for a line of 2.5 Mbit/s. On a slower one the new version fetches it.
_ENGINE_FETCH_LIMIT_SECONDS = 180.0
# What the desktop launcher stamps on a Runtime it starts. The launch set adds
# what that Runtime resolves its own tools through; the interpreter's `PYTHON*`
# settings travel with it too.
_DESKTOP_IDENTITY_ENV = (
    DESKTOP_RUNTIME_ID_ENV,
    DESKTOP_MANAGED_RUNTIME_ENV,
    DESKTOP_SHELL_ENV,
    DESKTOP_RUNTIME_ROOT_ENV,
    DESKTOP_BACKENDS_ROOT_ENV,
    DESKTOP_NPM_CLI_ENV,
    DESKTOP_APP_BUNDLE_DIR_ENV,
)
_DESKTOP_LAUNCH_ENV = (*_DESKTOP_IDENTITY_ENV, DESKTOP_NODE_BIN_ENV, "PATH")
OUTSIDE_DESKTOP_SESSION_WARNING = (
    "Warning: Avibe will run outside this Mac's desktop session, so credentials kept in the Keychain "
    "(GitHub CLI, Vault) will be unavailable until `vibe restart` is run from a terminal on this Mac's desktop."
)
_HANDED_OVER_NOTE = "scheduled by the running service for a caller outside the desktop session"
# A trigger is a label recorded with the job. A request's becomes one argument
# of the job's command, so it has to look like a label there too.
_TRIGGER_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_ALLOWED_OFFLINE_ACTIONS = frozenset({"storage_compact"})


def _validate_offline_action(offline_action: object, *, scope: str = "all") -> str | None:
    """Strictly allowlist offline actions executed while the runtime is stopped."""
    if offline_action is None:
        return None
    if not isinstance(offline_action, str) or offline_action not in _ALLOWED_OFFLINE_ACTIONS:
        raise ValueError(f"unsupported offline_action: {offline_action!r}")
    if offline_action == "storage_compact" and scope != "all":
        raise ValueError("offline_action 'storage_compact' requires scope='all'")
    return offline_action


def _run_offline_storage_compact(*, job_id: str, write: Callable[[str], None]) -> dict:
    """Run offline SQLite slimming + VACUUM while holding the exclusive service lock.

    Always returns a structured ``compact_result`` dict and persists it atomically
    to ``runtime.get_storage_compact_result_path()`` (mode 0600). Exceptions are
    caught and recorded so the restart supervisor always proceeds to bring the
    service and Web UI back online.
    """
    from storage import sqlite_slimming
    from storage.db import create_sqlite_engine

    started_at = time.monotonic()
    db_path = paths.get_sqlite_state_path()
    try:
        before_bytes = db_path.stat().st_size if db_path.exists() else 0
    except OSError:
        before_bytes = 0
    after_bytes: int | None = None
    auto_vacuum_after: str | None = None

    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(runtime.offline_maintenance())
            try:
                before_bytes = db_path.stat().st_size if db_path.exists() else 0
            except OSError:
                before_bytes = 0
            if not db_path.exists():
                compact_result = {
                    "ok": True,
                    "status": "succeeded",
                    "job_id": job_id,
                    "before_bytes": 0,
                    "after_bytes": 0,
                    "freed_bytes": 0,
                    "auto_vacuum_after": None,
                    "duration_seconds": _rounded_seconds(time.monotonic() - started_at),
                    "finished_at": _now_iso(),
                    "error": None,
                }
            else:
                engine = create_sqlite_engine(db_path=db_path, read_only=False)
                # LIFO cleanup closes SQLite before offline_maintenance releases the lock.
                stack.callback(engine.dispose)
                slim_result = sqlite_slimming.run_slim(engine, compact=True, db_path=db_path)
                run_status = str(slim_result.get("status") or "")
                compaction = slim_result.get("compaction")
                compaction_dict = compaction if isinstance(compaction, dict) else {}
                compaction_status = str(compaction_dict.get("status") or "")
                raw_mode = compaction_dict.get("auto_vacuum_mode")
                if isinstance(raw_mode, str) and raw_mode:
                    auto_vacuum_after = raw_mode
                if run_status != "ok":
                    status_label = run_status or "unknown"
                    error_msg = f"offline storage slimming ended with status: {status_label}"
                    compact_result = {
                        "ok": False,
                        "status": "failed",
                        "job_id": job_id,
                        "before_bytes": before_bytes,
                        "after_bytes": None,
                        "freed_bytes": None,
                        "auto_vacuum_after": auto_vacuum_after,
                        "duration_seconds": _rounded_seconds(time.monotonic() - started_at),
                        "finished_at": _now_iso(),
                        "error": error_msg,
                        "error_code": "slim_status",
                        "error_status": status_label,
                    }
                elif compaction_status in ("vacuumed", "skipped"):
                    compact_result = {
                        "ok": True,
                        "status": "succeeded",
                        "job_id": job_id,
                        "before_bytes": before_bytes,
                        "after_bytes": None,
                        "freed_bytes": None,
                        "auto_vacuum_after": auto_vacuum_after,
                        "duration_seconds": _rounded_seconds(time.monotonic() - started_at),
                        "finished_at": _now_iso(),
                        "error": None,
                    }
                else:
                    reason = str(compaction_dict.get("reason") or compaction_status or "unknown")
                    compact_result = {
                        "ok": False,
                        "status": "failed",
                        "job_id": job_id,
                        "before_bytes": before_bytes,
                        "after_bytes": None,
                        "freed_bytes": None,
                        "auto_vacuum_after": auto_vacuum_after,
                        "duration_seconds": _rounded_seconds(time.monotonic() - started_at),
                        "finished_at": _now_iso(),
                        "error": f"offline compaction did not complete: {reason}",
                        "error_code": "compact_deferred",
                        "error_reason": reason,
                    }
        # Stat after ExitStack closes the engine so WAL truncation is reflected on disk.
        if db_path.exists():
            try:
                after_bytes = db_path.stat().st_size
            except OSError:
                after_bytes = None
        if compact_result["after_bytes"] is None and after_bytes is not None:
            compact_result["after_bytes"] = after_bytes
            compact_result["freed_bytes"] = max(0, before_bytes - after_bytes)
        compact_result["duration_seconds"] = _rounded_seconds(time.monotonic() - started_at)
        compact_result["finished_at"] = _now_iso()
    except Exception as exc:  # noqa: BLE001 - compaction failure must never prevent restart recovery
        logger.warning("Offline storage compaction failed for job %s: %s", job_id, exc, exc_info=True)
        try:
            after_bytes = db_path.stat().st_size if db_path.exists() else None
        except OSError:
            after_bytes = None
        safe_error = sqlite_slimming.sanitize_storage_error(exc)
        compact_result = {
            "ok": False,
            "status": "failed",
            "job_id": job_id,
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
            "freed_bytes": max(0, before_bytes - after_bytes) if after_bytes is not None else None,
            "auto_vacuum_after": auto_vacuum_after,
            "duration_seconds": _rounded_seconds(time.monotonic() - started_at),
            "finished_at": _now_iso(),
            "error": safe_error,
            "error_code": "compact_failed",
        }

    result_path = runtime.get_storage_compact_result_path()
    try:
        result_path.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_json(result_path, compact_result)
    except OSError as exc:
        write(f"failed to persist storage compact result to {result_path}: {exc}")

    if compact_result["ok"]:
        write(
            "offline storage compaction succeeded "
            f"before_bytes={compact_result['before_bytes']} "
            f"after_bytes={compact_result['after_bytes']} "
            f"freed_bytes={compact_result['freed_bytes']} "
            f"auto_vacuum_after={compact_result['auto_vacuum_after']}"
        )
    else:
        write(f"offline storage compaction failed (continuing startup): {compact_result['error']}")
    return compact_result


class StartedRuntime(NamedTuple):
    """The process IDs launched by a restart."""

    service_pid: int
    ui_pid: int | None


def _live_ui_pid(candidate: object) -> int | None:
    """The UI pid a `running` status may carry, or None.

    Publishing the pid of a UI that has already exited makes the status file say
    the Web UI is serving when nothing is listening, and every reader of that
    file -- doctor, the dashboard, the CLI -- repeats it. Liveness is checked at
    the moment of the claim rather than assumed from the moment of the spawn.
    """

    if not isinstance(candidate, int) or candidate <= 0:
        return None
    return candidate if runtime.pid_alive(candidate) else None


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _restart_log_path(job_id: str) -> Path:
    paths.get_logs_dir().mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    return paths.get_logs_dir() / f"restart-{timestamp}-{job_id}.log"


def _pending_restart_path() -> Path:
    return paths.get_runtime_dir() / "pending_restart.json"


def mark_pending_restart(
    *,
    trigger: str,
    scope: str = "service",
    reason: str = "restart_in_progress",
    restart_job_id: str | None = None,
) -> dict:
    payload = {
        "trigger": trigger,
        "scope": scope,
        "reason": reason,
        "restart_job_id": restart_job_id,
        "created_at": _now_iso(),
        "created_at_epoch": time.time(),
    }
    path = _pending_restart_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    runtime.write_json(path, payload)
    return payload


def _consume_pending_restart_for_job(job_id: str) -> dict | None:
    path = _pending_restart_path()
    payload = runtime.read_json(path)
    if not isinstance(payload, dict):
        return None
    restart_job_id = payload.get("restart_job_id")
    if restart_job_id and restart_job_id != job_id:
        return None
    try:
        path.unlink()
    except OSError:
        logger.debug("Failed to remove pending restart marker", exc_info=True)
    return payload


def _prune_restart_logs(limit: int = _RESTART_LOG_RETENTION) -> None:
    try:
        logs = sorted(
            paths.get_logs_dir().glob("restart-*.log"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        logger.debug("Failed to list restart audit logs", exc_info=True)
        return
    for path in logs[limit:]:
        try:
            path.unlink()
        except OSError:
            logger.debug("Failed to prune restart audit log %s", path, exc_info=True)


def _write_status(payload: dict) -> None:
    status = {**payload, "updated_at": _now_iso()}
    outcome = status.get("upgrade_result")
    if outcome and status["ok"] is not None:
        installed = outcome["installed_version"]
        status["upgrade_result"] = upgrade_result(
            "installed_and_running" if status["ok"] else "installed_restart_blocked",
            installed, installed if status["ok"] else outcome["running_version"],
        )
        if refusal := status.get("startup_refusal"):
            status["upgrade_result"]["startup_refusal"] = refusal
    path = runtime.get_restart_status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    runtime.write_json(path, status)


def _read_recorded_pid() -> int | None:
    pid_path = paths.get_runtime_pid_path()
    try:
        pid = int(read_snapshot(pid_path, encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = None
    if pid and pid > 0:
        return pid
    return runtime.resolve_service_owner_pid()


def _read_recorded_ui_pid() -> int | None:
    pid_path = paths.get_runtime_ui_pid_path()
    try:
        pid = int(read_snapshot(pid_path, encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


def _replaced_runtime_environ() -> Mapping[str, str] | None:
    """The environment of the Runtime this job replaces, when one of its processes can be read.

    A recorded pid names that Runtime only while it still runs its role: the
    service is the service lock's owner, and the UI runs the UI server. A pid
    an unrelated process has reused is passed over.
    """

    service_pid = _read_recorded_pid()
    if service_pid and not runtime.service_lock_held_by(service_pid):
        service_pid = None
    ui_pid = _read_recorded_ui_pid() if runtime.ui_pid_file_points_to_running_ui() else None
    for pid in (service_pid, ui_pid):
        if not pid:
            continue
        try:
            return psutil.Process(pid).environ()
        except (psutil.Error, OSError):
            continue
    return None


def _desktop_launcher(source: Mapping[str, str], bundled: Path) -> Path:
    # Desktop records the pre-takeover launcher per physical home, even off PATH.
    with contextlib.suppress(KeyError, TypeError, ValueError, OSError):
        state = runtime.read_json(Path(source[DESKTOP_BACKENDS_ROOT_ENV]).parent / "desktop-migration.json")
        record = state["homes"][str(paths.physical_home(paths.get_vibe_remote_dir()))]
        launcher = Path(record["original_launcher"])
        if sys.platform == "win32":
            launcher = launcher.with_suffix(".cmd")
        if launcher.is_absolute() and is_desktop_trampoline(launcher):
            return launcher
    return bundled


def _restart_command_path(path: str) -> str:
    if sys.platform != "win32":
        return shlex.quote(path)
    # Plain paths work in cmd.exe and PowerShell. Use PowerShell quoting when needed.
    return path if re.fullmatch(r"[\w.:\\/-]+", path) else "& '" + path.replace("'", "''") + "'"


def desktop_restart_plan(launcher: str | None = None) -> tuple[str | None, str | None]:
    """Return the CLI launcher and any refusal. In the job only its actual interpreter counts."""
    from vibe.i18n import t

    try:
        pid = runtime.resolve_service_owner_pid()
        if not pid:
            return launcher, None
        source = psutil.Process(pid).environ()
        if not runtime.desktop_manages_environment(source) or not source.get(DESKTOP_RUNTIME_ROOT_ENV):
            return launcher, None
        if is_private_desktop_runtime_path(launcher or sys.executable, source):
            return launcher, None
        if launcher and is_desktop_trampoline(Path(launcher)):
            return launcher, None
        bundled = Path(source[DESKTOP_RUNTIME_ROOT_ENV]) / "bin" / ("vibe.cmd" if sys.platform == "win32" else "vibe")
        # The private wrapper runs python -m vibe without changing PATH. After a
        # script reinstall, pin its job to itself rather than rediscovering the script.
        if launcher and is_private_desktop_runtime_path(sys.executable, source):
            if bundled.is_file() and cache_running_vibe_path(str(bundled)) == str(bundled):
                return str(bundled), None
    except (psutil.Error, OSError, RuntimeError):
        return launcher, None
    path = _restart_command_path(str(_desktop_launcher(source, bundled)))
    return None, t("desktopRuntime.restartRefused", "en", path=path)


def _carry_desktop_identity() -> str:
    """Give the successor the replaced Runtime's desktop identity when it runs the same bundle.

    The identity lives only in the Runtime's environment, and this job inherits
    its caller's: a restart from a terminal would drop it, and the desktop would
    find an unmanaged Runtime. So it is read from the Runtime being replaced, or
    from this job's own environment when none of its processes is left to read.
    Only a successor started from that Runtime's own bundle carries it, with the
    rest of its launch set; other code is not that Runtime, and carries none.
    """

    source = _replaced_runtime_environ()
    if source is None:
        source = dict(os.environ)
    runtime_id = desktop_runtime_id(source)
    if runtime_id is None or not is_private_desktop_runtime_path(sys.executable, source):
        for key in _DESKTOP_IDENTITY_ENV:
            os.environ.pop(key, None)
        return "without a desktop identity"
    python_settings = {key for key in (*source, *os.environ) if key.startswith("PYTHON")}
    for key in (*_DESKTOP_LAUNCH_ENV, *sorted(python_settings)):
        value = source.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    return f"as desktop Runtime {runtime_id}"


def _remaining_service_pids_after_stop(*, prewarm: runtime.ServicePrewarm | None = None) -> list[int]:
    # Snapshot before scanning. A child exiting mid-scan cannot have its PID
    # recycled until we poll/wait again, but can still be in the scan result.
    parked = prewarm.pid if prewarm is not None else None
    owner_pid = runtime.service_occupant_pid()
    pids: list[int] = []
    if owner_pid:
        pids.append(owner_pid)
    pids.extend(runtime.extra_service_process_pids(owner_pid=owner_pid))
    return sorted(pid for pid in set(pids) if pid != parked)


def _read_starting_service_status() -> dict | None:
    status = runtime.read_status()
    if status.get("state") != "starting":
        return None
    return status


def _service_pid_from_status(status: dict | None) -> int | None:
    if status is None:
        return None
    pid = status.get("service_pid")
    return pid if isinstance(pid, int) and pid > 0 else None


def _rounded_seconds(seconds: float) -> float:
    return round(max(0.0, seconds), 3)


def _fail(payload: dict, error: str, log, return_code: int, *, started_at: float | None = None) -> int:
    if started_at is not None:
        durations = dict(payload.get("stage_durations") or {})
        durations["restart_total_seconds"] = _rounded_seconds(time.monotonic() - started_at)
        payload["stage_durations"] = durations
    payload.update(ok=False, state=RestartState.FAILED.value, error=error)
    _write_status(payload)
    log.write(f"{_now_iso()} {error}\n")
    log.flush()
    return return_code


def _runtime_ready_for_config(config) -> bool:
    has_configured_platform_credentials = getattr(config, "has_configured_platform_credentials", None)
    if callable(has_configured_platform_credentials):
        return bool(has_configured_platform_credentials())
    return bool(getattr(getattr(config, "slack", None), "bot_token", ""))


def _start_runtime_processes(
    start_ui: bool = True,
    *,
    service_start: runtime.ProcessStartInfo | None = None,
    ui_start: runtime.ProcessStartInfo | None = None,
    prewarm: runtime.ServicePrewarm | None = None,
    launcher: runtime.ServiceLauncher | None = None,
) -> StartedRuntime:
    """Start the service, and the UI when this job owns it.

    ``service_start`` and ``ui_start`` record what the start created, for a
    caller that has to undo it. ``launcher`` names another program than the one
    this job runs (`vibe/program_layer_switch.py`).
    """

    from core.services import settings as settings_service

    # Before the first status write, as `vibe start` claims: a successor that
    # would reuse another Runtime's process is refused with nothing announced.
    runtime.claim_desktop_runtime_start(include_ui=start_ui)
    paths.ensure_data_dirs()
    config = settings_service.load_config(default_factory=settings_service.default_config)
    # Service-only restart: the UI process was never stopped, so carry its
    # existing pid through EVERY status write — including the early
    # starting/setup writes and any failure path — so a crash mid-start can't
    # leave the status reporting ui_pid=None while the UI is still serving.
    preserved_ui_pid = None if start_ui else _read_recorded_ui_pid()

    if _runtime_ready_for_config(config):
        runtime.write_status("starting", None, None, preserved_ui_pid)
    else:
        runtime.write_status("setup", "missing platform credentials", None, preserved_ui_pid)

    service_pid = runtime.start_service(
        wait_for_ready=False,
        initial_ready_timeout=0,
        start_info=service_start,
        prewarm=prewarm,
        launcher=launcher,
    )
    if start_ui:
        bind_host = runtime.effective_ui_bind_host(config)
        ui_pid = runtime.start_ui(
            bind_host,
            config.ui.setup_port,
            wait_for_ready=False,
            start_info=ui_start,
            launcher=launcher,
        )
    else:
        ui_pid = preserved_ui_pid

    # Provisional, and never "running": holding the lock is not having started, so
    # this helper is not in a position to claim it. Both callers wait for the
    # service's own report and promote the status themselves. Claiming it here
    # published `running` to anyone reading the status file -- doctor, the Web UI --
    # for a process still migrating, which is the same wrong answer one layer down.
    if runtime.pid_alive(service_pid):
        runtime.write_status("starting", "waiting for service to finish starting", service_pid, ui_pid)
    else:
        failure = runtime.service_start_failure(service_pid)
        runtime.write_status("error", runtime.service_exited_detail(service_pid), service_pid, ui_pid)
        raise RuntimeError(
            failure["detail"] if failure
            else f"Vibe service process pid={service_pid} exited before acquiring the service lock"
        )

    return StartedRuntime(service_pid, ui_pid)


def _stop_ui_for_restart(runtime_ids: frozenset[str]) -> tuple[bool, dict[str, float | bool], float, int | None]:
    timings: dict[str, float | bool] = {}
    started_at = time.monotonic()
    stopped = runtime.stop_ui(timings, stop_remote_access=False, runtime_ids=runtime_ids)
    return bool(stopped), timings, _rounded_seconds(time.monotonic() - started_at), _read_recorded_ui_pid()


def _stop_service_for_restart(
    runtime_ids: frozenset[str],
    *,
    shutdown_reason: str = "restart",
    on_signaled: Callable[[], None] | None = None,
) -> tuple[bool, float]:
    started_at = time.monotonic()
    stopped = runtime.stop_service(runtime_ids=runtime_ids, shutdown_reason=shutdown_reason, on_signaled=on_signaled)
    return bool(stopped), _rounded_seconds(time.monotonic() - started_at)


def _stop_runtime_for_restart(
    stop_ui: bool = True,
    runtime_ids: frozenset[str] = frozenset(),
    *,
    on_signaled: Callable[[], None] | None = None,
) -> tuple[bool, dict[str, float | bool], float, int | None, bool, float]:
    if not stop_ui:
        # Service-only restart: leave the UI process untouched so the open Web
        # UI survives. Report its still-recorded pid; ``ui_stopped`` is True only
        # to satisfy the "did the UI stop" guard (we deliberately did not stop it).
        service_stopped, stop_service_seconds = _stop_service_for_restart(
            runtime_ids,
            shutdown_reason="service_restart",
            on_signaled=on_signaled,
        )
        return True, {}, 0.0, _read_recorded_ui_pid(), service_stopped, stop_service_seconds
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="avibe-restart-stop") as executor:
        ui_future = executor.submit(_stop_ui_for_restart, runtime_ids)
        service_future = executor.submit(_stop_service_for_restart, runtime_ids, on_signaled=on_signaled)
        ui_stopped, ui_timings, stop_ui_seconds, ui_pid = ui_future.result()
        service_stopped, stop_service_seconds = service_future.result()
    return ui_stopped, ui_timings, stop_ui_seconds, ui_pid, service_stopped, stop_service_seconds


def _wait_for_service_lock_release(timeout: float = _SERVICE_LOCK_RELEASE_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        available, _holder_pid = runtime.service_instance_lock_available()
        if available:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_SERVICE_LOCK_RELEASE_POLL_INTERVAL_SECONDS, remaining))


def _start_runtime_environment_prewarm() -> threading.Thread | None:
    """Resolve login-shell PATH concurrently with stopping the old runtime.

    Populates ``vibe.login_path._runtime_path``'s process cache so
    ``start_service`` and ``start_ui`` hit cache instead of spawning an
    interactive login shell serially after the old service exits.
    """
    if os.name == "nt" or is_desktop_managed_runtime(os.environ):
        return None

    def _prewarm() -> None:
        try:
            runtime.runtime_environment()
        except Exception:  # noqa: BLE001 - best-effort cache warm; start_service retries cleanly
            logger.debug("Background runtime environment pre-warm failed", exc_info=True)

    thread = threading.Thread(target=_prewarm, name="avibe-login-path-prewarm", daemon=True)
    thread.start()
    return thread


def _run_restart_job(
    *,
    job_id: str,
    delay_seconds: float,
    vibe_path: str | None,
    trigger: str,
    scope: str = "all",
    prepare_show_runtime: bool = False,
    offline_action: str | None = None,
    switch: ProgramSwitch | None = None,
    back_to: str | None = None,
) -> int:
    validated_offline_action = _validate_offline_action(offline_action, scope=scope)
    # "service": restart only the service process, leaving the Web UI process
    # running (a config change shouldn't tear down the open Web UI). "all"
    # (default, e.g. CLI `vibe restart` / upgrades) restarts both.
    restart_ui = scope != "service"
    from storage.migrations import guard_source_checkout_default_state_bootstrap

    guard_source_checkout_default_state_bootstrap()
    log_path = _restart_log_path(job_id)
    safe_cwd = get_safe_cwd()
    _prune_restart_logs()

    with log_path.open("a", encoding="utf-8") as log, contextlib.ExitStack() as stack:
        def write(message: str) -> None:
            log.write(f"{_now_iso()} {message}\n")
            log.flush()

        stage_durations: dict[str, float | bool] = {}

        def record_duration(name: str, duration: float) -> float:
            stage_durations[name] = duration
            payload["stage_durations"] = dict(stage_durations)
            _write_status(payload)
            write(f"{name} completed in {duration:.3f}s")
            return duration

        def mark_duration(name: str, started_at: float) -> float:
            return record_duration(name, _rounded_seconds(time.monotonic() - started_at))

        def fail(error: str, return_code: int, *, started_at: float | None = None) -> int:
            """Record a terminal restart failure for operator-visible retry."""

            return _fail(payload, error, log, return_code, started_at=started_at)

        old_pid = _read_recorded_pid()
        payload = {
            "ok": None,
            "job_id": job_id,
            # Record this restart job's own pid (and start time) so a watcher
            # (e.g. the incus regression supervisor) can tell a live restart from a
            # stale status left by a killed job or a reboot, and from an unrelated
            # process that later reused the pid. Matches the key schedule_restart
            # seeds with the spawned subprocess pid (this process is that pid).
            "supervisor_pid": os.getpid(),
            "supervisor_start_token": runtime.process_start_token(os.getpid()),
            "state": RestartState.SCHEDULED.value if delay_seconds > 0 else RestartState.RUNNING.value,
            "trigger": trigger,
            "delay_seconds": delay_seconds,
            "scope": scope,
            "old_pid": old_pid,
            "new_pid": None,
            "log_path": str(log_path),
            "error": None,
            "created_at": _now_iso(),
            "stage_durations": stage_durations,
        }
        if validated_offline_action is not None:
            payload["offline_action"] = validated_offline_action
        # Keeps every other restart out, on the way there and on the way back.
        if program := switch.program if switch is not None else back_to:
            payload["program"] = program
        if trigger == "upgrade":
            from vibe import __version__

            # The supervisor runs from the newly selected launcher. A released
            # scheduler may not have recorded which release it was replacing.
            outcome = install_restart_result(job_id)
            if outcome is not None:
                outcome["installed_version"] = __version__
                payload["upgrade_result"] = outcome
        _write_status(payload)
        restart_started_at = time.monotonic()
        write(f"restart job scheduled trigger={trigger!r} delay_seconds={delay_seconds!r} old_pid={old_pid!r}")

        if delay_seconds > 0:
            delay_started_at = time.monotonic()
            time.sleep(delay_seconds)
            mark_duration("delay_seconds_actual", delay_started_at)
            payload["state"] = RestartState.RUNNING.value
            _write_status(payload)
            write("restart job started after delay")
            restart_started_at = time.monotonic()

        # Whoever asked, a desktop caller restarts only its own Runtime. Nothing
        # has been stopped yet, and nothing is. The ids it acts for are read
        # before the carry below rewrites its environment, and each stop asks
        # them again of the processes it is about to signal.
        provenance = desktop_caller_provenance()
        refusal = runtime.desktop_provenance_refusal(include_ui=restart_ui, runtime_ids=provenance)
        if refusal is not None:
            return fail(f"restart refused: {refusal}", 3, started_at=restart_started_at)
        if trigger == "cli":
            _, message = desktop_restart_plan()
            if message:
                return fail(message, 3, started_at=restart_started_at)
        if refusal := remote_restart_refusal():
            payload.update(code=refusal['code'], reason=refusal['reason'])
            return fail(refusal['message'], 3, started_at=restart_started_at)
        if switch is not None and (refusal := switch.prepare(log)):
            return fail(refusal, 3, started_at=restart_started_at)
        if trigger == "upgrade":
            # The old version answers on while the engine of this one is fetched. Fetched after
            # the stop, every conversation on the Model Hub would wait for it.
            fetch_started_at = time.monotonic()
            write(f"Model Hub engine of this version: {_fetch_packaged_engine(log)}")
            mark_duration("fetch_engine_seconds", fetch_started_at)
        write(f"relaunching {_carry_desktop_identity()}")
        env_prewarm = _start_runtime_environment_prewarm()
        if env_prewarm is not None:
            stack.callback(env_prewarm.join)
        prewarm = None
        # The parked interpreter imports this job's own program.
        if os.name == "posix" and validated_offline_action is None and switch is None:
            prewarm = runtime.ServicePrewarm()
            # Registered before dispatch; the stop executor joins even if UI
            # stop raises. Only successful service publication transfers ownership.
            stack.callback(prewarm.abort)
        if validated_offline_action is None and trigger != "upgrade" and old_pid:
            from vibe.internal_client import managed_restart_drain_sync

            drain_started_at = time.monotonic()
            drained = managed_restart_drain_sync("prepare", job_id, expected_pid=old_pid)
            mark_duration("online_drain_seconds", drain_started_at)
            if drained is not None:
                # The service may have received prepare without replying.
                # Withdraw only if the ordinary restart itself fails.
                def withdraw_drain() -> None:
                    if payload["state"] != RestartState.SUCCEEDED.value:
                        managed_restart_drain_sync("abort", job_id, expected_pid=old_pid)

                stack.callback(withdraw_drain)
            if not drained:
                write("restart handoff not confirmed")
                # The fallback may replace a hung service, but does not grant
                # permission to stop a different Controller that took over.
                holder_pid = None
                with contextlib.suppress(OSError):
                    holder_pid = runtime.service_lock_holder_pid()
                if holder_pid is not None and holder_pid != old_pid:
                    return fail("service owner changed before ordinary restart", 3, started_at=restart_started_at)
        write("stopping UI and service" if restart_ui else "stopping service (Web UI kept running)")
        if switch is not None:
            switch.stopping()
        stop_runtime_started_at = time.monotonic()
        try:
            ui_stopped, ui_timings, stop_ui_seconds, ui_pid, stopped, stop_service_seconds = _stop_runtime_for_restart(
                stop_ui=restart_ui,
                runtime_ids=provenance,
                on_signaled=prewarm.start if prewarm else None,
            )
        except runtime.DesktopRuntimeClaimRefused as exc:
            return fail(f"restart refused: {exc}", 3, started_at=restart_started_at)
        except Exception as exc:
            return fail(f"stop runtime failed: {exc}", 2, started_at=restart_started_at)
        if prewarm is not None and prewarm.process is None:
            prewarm = None  # No signal, scoped launch or spawn failure: ordinary start.
        stage_durations.update(ui_timings)
        record_duration("stop_ui_total_seconds", stop_ui_seconds)
        record_duration("stop_service_seconds", stop_service_seconds)
        mark_duration("stop_runtime_seconds", stop_runtime_started_at)
        if restart_ui and ui_pid and ui_stopped is False and runtime.pid_alive(ui_pid):
            return fail(f"UI pid {ui_pid} did not stop", 2, started_at=restart_started_at)
        if restart_ui:
            from vibe.desktop_backends import reap_abandoned_desktop_backend_installs

            # The UI owns backend installs. One killed before it drained them
            # leaves the installer tree running, and the successor must not
            # start while it is. The trees reaped are those of the Runtime the
            # job acts for; a caller naming two Runtimes acts for neither.
            if len(provenance) < 2 and not reap_abandoned_desktop_backend_installs(*provenance):
                return fail("desktop backend installer processes did not stop", 2, started_at=restart_started_at)
        if stopped is False:
            remaining_service_pids = _remaining_service_pids_after_stop(prewarm=prewarm)
            if remaining_service_pids:
                payload["remaining_service_pids"] = remaining_service_pids
                pid_list = ",".join(str(pid) for pid in remaining_service_pids)
                return fail(
                    f"service stop failed; remaining service pid(s): {pid_list}",
                    2,
                    started_at=restart_started_at,
                )

        wait_lock_release_started_at = time.monotonic()
        if not _wait_for_service_lock_release():
            mark_duration("wait_service_lock_release_seconds", wait_lock_release_started_at)
            return fail("service lock did not release after stopping runtime", 2, started_at=restart_started_at)
        mark_duration("wait_service_lock_release_seconds", wait_lock_release_started_at)

        if validated_offline_action == "storage_compact":
            compact_started_at = time.monotonic()
            payload["stage"] = "compacting"
            payload["detail"] = "compacting database"
            _write_status(payload)
            runtime.write_status("restarting", "compacting database", None, None)
            write("running offline storage compaction")
            compact_result = _run_offline_storage_compact(job_id=job_id, write=write)
            payload["compact_result"] = compact_result
            payload.pop("stage", None)
            payload.pop("detail", None)
            mark_duration("offline_compact_seconds", compact_started_at)

        if outcome := payload.get("upgrade_result"):
            # The old runtime has stopped; no successor is confirmed yet.
            outcome["running_version"] = None
        if switch is not None:
            copy_started_at = time.monotonic()
            refusal = switch.stopped()
            mark_duration("database_copy_seconds", copy_started_at)
            if refusal:
                return fail(refusal, 2, started_at=restart_started_at)
        write("starting service")
        service_start = runtime.ProcessStartInfo()
        ui_start = runtime.ProcessStartInfo()

        def refuse_start(exc: runtime.DesktopRuntimeClaimRefused) -> int:
            # The successor claims exactly as `vibe start` does: a process of
            # another Runtime is neither adopted nor recorded as this one, and
            # only what this start created is stopped.
            runtime.roll_back_start(service_start, ui_start)
            return fail(f"restart refused: {exc}", 3, started_at=restart_started_at)

        start_since = time.time()

        def recorded_start_failure(pid: int | None) -> dict | None:
            if not pid:
                return None
            failure = runtime.service_start_failure(pid, since=start_since)
            if failure and (refusal := failure.get("startup_refusal")):
                payload["startup_refusal"] = refusal
            return failure

        try:
            join_started_at = time.monotonic()
            if env_prewarm is not None:
                env_prewarm.join()
            mark_duration("login_path_join_seconds", join_started_at)
            start_runtime_started_at = time.monotonic()
            with switch.starting() if switch is not None else contextlib.nullcontext() as launcher:
                started = _start_runtime_processes(
                    start_ui=restart_ui, service_start=service_start, ui_start=ui_start, prewarm=prewarm,
                    launcher=launcher,
                )
            new_pid, ui_pid = started.service_pid, started.ui_pid
        except runtime.DesktopRuntimeClaimRefused as exc:
            return refuse_start(exc)
        except Exception as exc:
            technical = f"start runtime failed: {exc}"
            if (failure := recorded_start_failure(service_start.pid)) and "startup_refusal" in failure:
                return fail(failure["detail"], 1, started_at=restart_started_at)
            return fail(technical, 1, started_at=restart_started_at)
        mark_duration("start_runtime_seconds", start_runtime_started_at)

        service_status = runtime.read_status()
        if not new_pid:
            new_pid = _service_pid_from_status(_read_starting_service_status())
            service_status = runtime.read_status()
        if not new_pid or not runtime.pid_alive(new_pid):
            failure = recorded_start_failure(new_pid)
            if failure is not None:
                return fail(failure["detail"], 3, started_at=restart_started_at)
            technical = "start runtime completed but service pid is not alive"
            return fail(technical, 3, started_at=restart_started_at)
        if not runtime.service_pid_recorded(new_pid):
            write(f"start runtime returned while service pid={new_pid} is still acquiring its lock")
        wait_lock_started_at = time.monotonic()
        # Asked unconditionally, and asked of the SERVICE rather than of the lock.
        # Holding the lock was never the end of starting up -- the database is
        # migrated and the controller built after it -- so a job that skipped this
        # whenever the lock had already been taken was skipping it in exactly the
        # case a bad migration produces: lock acquired, then dead, then a restart
        # recorded as succeeded over an instance with nothing running.
        # `wait_for_service_ready` also resolves the real holder, since under a
        # delegated user scope the returned pid may be a launcher that never
        # records itself.
        def startup_progress(detail: str) -> None:
            write(detail)
            payload["detail"] = detail
            _write_status(payload)
            runtime.write_status("starting", detail, new_pid, _live_ui_pid(ui_pid))

        resolved_pid = runtime.wait_for_service_ready(
            new_pid, timeout=runtime.SERVICE_SLOW_START_TIMEOUT_SECONDS, on_progress=startup_progress,
        )
        if resolved_pid is None:
            mark_duration("wait_service_lock_seconds", wait_lock_started_at)
            error = f"service pid {new_pid} did not finish starting"
            alive = runtime.pid_alive(new_pid)
            failure = None if alive else recorded_start_failure(new_pid)
            if failure is not None:
                error = failure["detail"]
                runtime.write_status("error", error, new_pid, _live_ui_pid(ui_pid))
            elif runtime.pid_alive(new_pid) and runtime.service_instance_migrating(new_pid):
                error = (
                    f"service pid {new_pid} is still migrating after the "
                    f"{runtime.SERVICE_MIGRATION_TIMEOUT_SECONDS:.0f}-second startup hard cap"
                )
            return fail(error, 3, started_at=restart_started_at)
        try:
            runtime.claim_ready_service(resolved_pid, started_pid=new_pid)
        except runtime.DesktopRuntimeClaimRefused as exc:
            mark_duration("wait_service_lock_seconds", wait_lock_started_at)
            return refuse_start(exc)
        new_pid = resolved_pid
        mark_duration("wait_service_lock_seconds", wait_lock_started_at)
        recorded_ui_pid = service_status.get("ui_pid") if service_status else ui_pid
        runtime.write_status("running", f"pid={new_pid}", new_pid, _live_ui_pid(recorded_ui_pid))

        if switch is not None and (refusal := switch.ready()):
            return fail(refusal, 3, started_at=restart_started_at)
        mark_duration("restart_total_seconds", restart_started_at)
        payload.pop("detail", None)
        payload.update(ok=True, state=RestartState.SUCCEEDED.value, new_pid=new_pid, error=None)
        _write_status(payload)
        write(f"restart job succeeded new_pid={new_pid}")

        if restart_ui:
            from vibe.install_generations import collect_install_generations

            collect_install_generations(vibe_path)

        if prepare_show_runtime:
            base_env = get_restart_environment(vibe_path=vibe_path)
            env = base_env.copy() if base_env is not None else os.environ.copy()
            env[RUNTIME_PREPARE_AUTOMATIC_ENV] = "1"
            prepare_command = [
                *get_restart_command(vibe_path=vibe_path),
                "runtime",
                "prepare",
                "--strict",
            ]
            write("preparing Show Runtime after service restart")
            prepare_started_at = time.monotonic()
            try:
                prepare_result = subprocess.run(
                    prepare_command,
                    cwd=safe_cwd,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    text=True,
                    check=False,
                    timeout=300,
                )
                if prepare_result.returncode != 0:
                    write(f"Show Runtime preparation failed with exit code {prepare_result.returncode}")
                else:
                    write("Show Runtime preparation succeeded")
            except subprocess.TimeoutExpired:
                write("Show Runtime preparation timed out after 300 seconds")
            except Exception as exc:
                write(f"Show Runtime preparation skipped: {exc}")
            finally:
                mark_duration("prepare_show_runtime_seconds", prepare_started_at)

        pending_restart = _consume_pending_restart_for_job(job_id)
        if pending_restart is not None:
            write(
                "scheduling pending follow-up restart "
                f"trigger={pending_restart.get('trigger')!r} scope={pending_restart.get('scope')!r}"
            )
            try:
                schedule_restart(
                    delay_seconds=0.0,
                    vibe_path=vibe_path,
                    trigger=str(pending_restart.get("trigger") or "pending-restart"),
                    scope=str(pending_restart.get("scope") or "service"),
                )
            except Exception as exc:
                payload["pending_restart"] = {"scheduled": False, "error": str(exc)}
                _write_status(payload)
                write(f"failed to schedule pending follow-up restart: {exc}")

        return 0


def _fetch_packaged_engine(log: IO[str]) -> str:
    """Never a reason not to restart: without it the new version fetches the engine itself."""
    try:
        from vibe.model_hub_runtime.installer import fetch_packaged_engine

        return fetch_packaged_engine(_ENGINE_FETCH_LIMIT_SECONDS, log)
    except Exception as exc:  # noqa: BLE001
        return f"not fetched: {exc}"


def remote_restart_refusal() -> dict | None:
    """Open the Remote Access credentials as the next start will, before shutdown.

    They have a key file of their own, so the login session does not matter.
    Never accept a previous runtime's cached success. A delayed job repeats
    this test in the actual successor environment just before shutdown.
    """
    from config.v2_config import V2Config

    def binding():
        # As the next start reads it: of a damaged file, the last good binding.
        return V2Config.read_network().remote_access.vibe_cloud

    def refused(reason, code='remote_access_outside_gui_session'):
        message = f'Restart refused before shutdown: cannot open Remote Access credentials ({reason}).'
        return {'ok': False, 'error': code, 'code': code, 'reason': reason, 'message': message}

    try:
        cloud = binding()
    except FileNotFoundError:
        return None
    except OSError:
        return refused('remote_access_config_unavailable')
    if not cloud.enabled or not cloud.has_sealed_credentials():
        return None
    from vibe import system_secrets

    result = []

    def prove():
        try:
            _, status = system_secrets.resolve_remote_access(cloud, bypass_agent=True)
            # What this version cannot read is paused already; the way out is an update.
            if status.state in ('needs_mac_approval', 'outside_gui_session') and status.reason != 'unsupported_credential':
                result.append(refused(status.reason, status.error))
            elif binding() != cloud:
                result.append(refused('credential_changed'))
            else:
                result.append(None)
        except Exception:
            result.append(refused('avault_unavailable'))

    worker = threading.Thread(target=prove, daemon=True, name='restart-unseal-proof')
    worker.start()
    worker.join(timeout=5)
    return result[0] if result else refused('avault_timeout')


def outside_desktop_session() -> bool:
    """Whether this Mac has a desktop session and this process is not in it.

    A process joins the login session of whatever starts it, and only the
    desktop session reaches the Keychain. False wherever that is not in
    question or cannot be told: off macOS, in a desktop-managed Runtime, with
    nobody logged in at the desktop, and when the probe is inconclusive.
    """

    if platform.system() != "Darwin" or is_desktop_managed_runtime():
        return False
    try:
        context = macos_session_diagnostics.MacOSSessionProbe().capture_context()
    except Exception:  # noqa: BLE001 - a session that cannot be read never blocks a start
        return False
    return context.asid_match is False


class HandOverRefused(Exception):
    """This service does not restart onto the install generation a hand-over names."""


def _job_generation(vibe_path: str | None, python_executable: str | None) -> str | None:
    """Name the managed install generation a job seeded with these arguments runs from.

    ``None`` for anything outside this home's managed generations, such as a
    virtualenv or a source checkout: an install only the caller can name.
    """

    root = atomic_uv_install_root()
    if python_executable:
        generation = _generation_for_path(Path(python_executable), root)
    else:
        launcher = get_running_vibe_path(vibe_path=vibe_path)
        generation = _launcher_generation(Path(launcher), root) if launcher else None
    return generation.name if generation is not None else None


#: How long a restart status whose job cannot be verified counts as under way:
#: a just-seeded one without a pid, or a live pid whose identity cannot be read.
_SEED_GRACE_SECONDS = 60.0
_CHANGE_POLL_SECONDS = 0.2
# Almost three times the slowest restart seen on a database of many gigabytes (216 s; the usual
# one takes 7 to 21 s). A job that hangs must not keep Avibe from being started for good.
_CHANGE_LIMIT_SECONDS = 10 * 60.0


def restart_under_way() -> dict | None:
    """The record of the restart that genuinely runs now. A stale one never blocks a restart."""

    path = runtime.get_restart_status_path()
    record = runtime.read_json(path) or {}
    pid = record.get("supervisor_pid")
    if isinstance(pid, int) and not runtime.pid_alive(pid):
        # A job that has exited runs no restart, whatever its status says.
        return None
    # A live pid is the job only while its recorded identity matches: a pid
    # reclaimed by an unrelated process (notably across a reboot) would
    # otherwise keep blocking restarts until that process exits.
    return record if restart_record_is_pending(record, path, grace_seconds=_SEED_GRACE_SECONDS) else None


def _change_of_program_under_way() -> bool:
    """Whether the job of a change of program still lives: on the way there, on the way back, and between the two,
    where its record says for a moment that it is over."""

    record = runtime.read_json(runtime.get_restart_status_path()) or {}
    if not record.get("program"):
        return False
    pid, token = record.get("supervisor_pid"), record.get("supervisor_start_token")
    if isinstance(pid, int) and token is not None:
        if pid == os.getppid():
            return False  # `_start_afresh`: that job waits for this very start.
        # A job that has ended keeps its number and its token until it is collected, and is not alive.
        if runtime.pid_alive(pid) and runtime.process_start_token(pid) == token:
            return True
    return restart_under_way() is not None


def wait_for_a_change_of_program(tell: Callable[[], None] = lambda: None) -> bool:
    """Called by every `vibe start`: one that meets a change of program waits until its job has ended.

    `tell` is called once when it has to wait. True says that it met one, and that it is over.

    The desktop app starts Avibe by itself once nothing has answered for six
    seconds, which a change can take. That start is still the program being
    left: it would put up the old service or the old pages between the stop and
    the new start, or take the new pages for a leftover, and the service and
    the pages would be two programs until the next restart.
    """

    if not _change_of_program_under_way():
        return False
    tell()
    end = time.monotonic() + _CHANGE_LIMIT_SECONDS
    while time.monotonic() < end:
        time.sleep(_CHANGE_POLL_SECONDS)
        if not _change_of_program_under_way():
            return True
    return False


def _hand_over_to_service(arguments: Mapping[str, object]) -> dict | None:
    """Have the running service seed this restart, when it is in the desktop session.

    The service runs its own launcher, never one it is handed, so the request
    carries no path: it names the generation this caller's job would run, and
    the service refuses when its launcher selects another. ``None`` when the
    restart was not handed over: this caller's install is not a managed
    generation, no service answers, it is not in the desktop session itself, it
    is a desktop-managed Runtime, it predates the hand-over, or it refused.
    """

    generation = _job_generation(arguments["vibe_path"], arguments["python_executable"])  # type: ignore[arg-type]
    if generation is None:
        return None
    identity = internal_client.health_identity_sync()
    if (
        identity is None
        or identity.get("macos_login_session_state") != "healthy"
        or identity.get("desktop_runtime_id") is not None
    ):
        return None
    requested_offline_action = arguments.get("offline_action")
    if requested_offline_action is not None:
        # Check capability BEFORE sending the restart RPC: an older service that
        # predates offline_action would ignore the unknown field and spawn a
        # normal restart supervisor, so we must never fall through after calling
        # schedule_restart_sync.
        supported_actions = identity.get("supported_offline_actions")
        if not isinstance(supported_actions, list) or requested_offline_action not in supported_actions:
            return None
    handover_request = {
        "delay_seconds": arguments["delay_seconds"],
        "trigger": arguments["trigger"],
        "scope": arguments["scope"],
        "prepare_show_runtime": arguments["prepare_show_runtime"],
        "generation": generation,
    }
    if requested_offline_action is not None:
        handover_request["offline_action"] = requested_offline_action
    payload = internal_client.schedule_restart_sync(handover_request)
    if payload is None:
        return None
    return {**payload, "handed_over": True}


def schedule_restart(
    *,
    delay_seconds: float = 0.0,
    vibe_path: str | None = None,
    trigger: str = "cli",
    scope: str = "all",
    prepare_show_runtime: bool = False,
    python_executable: str | None = None,
    source_checkout: Path | None = None,
    try_activation: bool = False,
    offline_action: str | None = None,
    program: str | None = None,
) -> dict:
    """Serialize restart seeding with staged install activation.

    The job, and the service it starts, join the login session of the process
    that seeds it. On macOS a caller outside the user's desktop session
    therefore hands the seeding to the running service when that is inside it,
    and the result carries ``handed_over``. Otherwise it seeds the job itself,
    as a caller in the desktop session always does, and says what the service
    will be missing.
    """
    from storage.migrations import guard_source_checkout_default_state_bootstrap

    validated_offline_action = _validate_offline_action(offline_action, scope=scope)
    guard_source_checkout_default_state_bootstrap()
    arguments = {
        "delay_seconds": delay_seconds,
        "vibe_path": vibe_path,
        "trigger": trigger,
        "scope": scope,
        "prepare_show_runtime": prepare_show_runtime,
        "python_executable": python_executable,
        "offline_action": validated_offline_action,
    }
    if source_checkout is not None:
        if (python_executable != sys.executable or source_checkout != runtime.get_project_root()
                or not (source_checkout / 'pyproject.toml').is_file()):
            raise ValueError('source restart must name this running checkout and interpreter')
        arguments['source_checkout'] = source_checkout
    outside = outside_desktop_session()
    with atomic_upgrade_lock(timeout_seconds=0) if try_activation else atomic_upgrade_lock():
        if outside and source_checkout is None:
            # Activation stays held here until the service answers: its seed is
            # serialized by this lock, which it therefore does not take.
            handed_over = _hand_over_to_service(arguments)
            if handed_over is not None:
                # A released service can seed the job without writing our new
                # display metadata. The caller still holds activation here.
                if trigger == "upgrade" and isinstance(handed_over.get("job_id"), str):
                    record_install_restart_locked(job_id=handed_over["job_id"])
                return handed_over
            print(OUTSIDE_DESKTOP_SESSION_WARNING, file=sys.stderr)
        return _schedule_restart_locked(
            **arguments,
            program=program,
            note=OUTSIDE_DESKTOP_SESSION_WARNING if outside else None,
        )


def schedule_handed_over_restart(request: Mapping[str, object]) -> dict:
    """Seed this service's own restart for a caller outside the desktop session.

    The job runs the launcher this service restarts itself with, as a restart
    from the Web UI does. Nothing in the request is executed and it carries no
    path: beside when and what to restart, it names the install generation the
    caller's restart is for, and ``HandOverRefused`` is raised when this
    service's launcher does not select that generation, so that the caller
    seeds its own job. ``ValueError`` is raised for a malformed request.

    The caller holds activation until this returns, so the lock is not taken
    here: taking it would wait on the caller, which is waiting on this. Nothing
    is handed on either, whatever session this process is in.
    """
    from storage.migrations import guard_source_checkout_default_state_bootstrap

    delay_seconds = request.get("delay_seconds", 0.0)
    trigger = request.get("trigger", "cli")
    scope = request.get("scope", "all")
    prepare_show_runtime = request.get("prepare_show_runtime", False)
    generation = request.get("generation")
    offline_action = request.get("offline_action")
    if (
        isinstance(delay_seconds, bool)
        or not isinstance(delay_seconds, (int, float))
        or not math.isfinite(delay_seconds)
        or delay_seconds < 0
        or not isinstance(trigger, str)
        or _TRIGGER_LABEL_RE.match(trigger) is None
        or scope not in ("all", "service")
        or not isinstance(prepare_show_runtime, bool)
        or not isinstance(generation, str)
        or not generation
    ):
        raise ValueError("invalid restart request")
    validated_offline_action = _validate_offline_action(offline_action, scope=scope)
    launcher = get_running_vibe_path()
    if launcher is None or _job_generation(launcher, None) != generation:
        raise HandOverRefused("this service does not restart onto the requested install generation")
    guard_source_checkout_default_state_bootstrap()
    return _schedule_restart_locked(
        delay_seconds=float(delay_seconds),
        vibe_path=launcher,
        trigger=trigger,
        scope=scope,
        prepare_show_runtime=prepare_show_runtime,
        python_executable=None,
        note=_HANDED_OVER_NOTE,
        offline_action=validated_offline_action,
    )


def _schedule_restart_locked(
    *,
    delay_seconds: float,
    vibe_path: str | None,
    trigger: str,
    scope: str,
    prepare_show_runtime: bool,
    python_executable: str | None,
    note: str | None = None,
    source_checkout: Path | None = None,
    offline_action: str | None = None,
    program: str | None = None,
) -> dict:
    """Spawn the detached restart job while the caller owns activation.

    ``note`` is recorded in the job's log: who seeded it, or what its service
    will be missing.
    """
    validated_offline_action = _validate_offline_action(offline_action, scope=scope)
    if refusal := remote_restart_refusal():
        return refusal
    # A change of program decides for minutes whether it stays, and no other job may stop or start
    # Avibe meanwhile. The caller holds activation, so two cannot both find the way free.
    if (running := restart_under_way()) is not None and (program is not None or running.get("program")):
        return {
            "ok": False, "error": "update_in_progress", "code": "update_in_progress",
            "message": "Avibe is already restarting to change its version. Try again in a moment.",
        }
    job_id = uuid.uuid4().hex[:12]
    entry = "from vibe._fast_cli import main; main()"
    if source_checkout is not None:
        # The caller's source is not necessarily installed in this Python.
        command = [python_executable, '-I', '-c',
                   f'import sys; sys.path.insert(0, sys.argv.pop(1)); {entry}', str(source_checkout)]
    elif not python_executable and (launcher := get_running_vibe_path(vibe_path=vibe_path)):
        command = [launcher]
    else:
        command = [python_executable or sys.executable, "-c", entry]
    command.append("__restart-supervisor")
    command.extend(["--job-id", job_id, "--delay-seconds", str(delay_seconds), "--trigger", trigger])
    if scope != "all":
        command.extend(["--scope", scope])
    if vibe_path:
        command.extend(["--vibe-path", vibe_path])
    if prepare_show_runtime:
        command.append("--prepare-show-runtime")
    if validated_offline_action is not None:
        command.extend(["--offline-action", validated_offline_action])
    if program is not None:
        command.extend(["--program", program])
    env = get_restart_environment(vibe_path=vibe_path)
    if python_executable:
        env = dict(os.environ if env is None else env)
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
    log_path = _restart_log_path(job_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # Seed the status BEFORE spawning the job so the child's own writes (which set
    # state="running" plus its pid and start time) always land afterwards and are
    # never clobbered. A zero-delay restart could otherwise race the parent's
    # "scheduled" write on top of the child's "running" write, hiding the active
    # restart from the supervisor and making it treat the stopped service as a
    # crash. The job records its real supervisor_pid once it starts.
    payload = {
        "ok": None,
        "job_id": job_id,
        "state": RestartState.SCHEDULED.value,
        "trigger": trigger,
        "scope": scope,
        "delay_seconds": delay_seconds,
        "supervisor_pid": None,
        "old_pid": _read_recorded_pid(),
        "new_pid": None,
        "log_path": str(log_path),
        "error": None,
        "created_at": _now_iso(),
    }
    if validated_offline_action is not None:
        payload["offline_action"] = validated_offline_action
    if program is not None:
        payload["program"] = program
    if trigger == "upgrade":
        record_install_restart_locked(job_id=job_id)
        if outcome := install_restart_result(job_id):
            payload["upgrade_result"] = outcome
    _write_status(payload)
    try:
        with log_path.open("a", encoding="utf-8") as log, contextlib.ExitStack() as stack:
            log.write(f"{_now_iso()} spawning restart supervisor job_id={job_id} delay_seconds={delay_seconds!r}\n")
            if note:
                log.write(f"{_now_iso()} {note}\n")
            log.flush()
            process = subprocess.Popen(
                command,
                stdin=None,
                stdout=log,
                stderr=subprocess.STDOUT,
                close_fds=True,
                cwd=get_safe_cwd(),
                **runtime._owned_python_options(command, runtime.independent_process_env(env)),
                **isolated_subprocess_kwargs(),
            )
    except OSError as exc:
        # The seed status above is now "scheduled"; if the job can't be spawned
        # (bad cached vibe path, missing executable, permission/log-open error) no
        # child will ever overwrite it, leaving a permanently pending restart in
        # `vibe status`. Mark it failed before propagating.
        payload.update(
            ok=False,
            state=RestartState.FAILED.value,
            error=f"failed to spawn restart supervisor: {exc}",
        )
        _write_status(payload)
        _prune_restart_logs()
        raise
    # Surface the spawned pid to the caller without rewriting the status (that
    # would reintroduce the race); the job writes its own pid on disk when it runs.
    payload["supervisor_pid"] = process.pid
    _prune_restart_logs()
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--delay-seconds", type=float, default=0.0)
    parser.add_argument("--trigger", default="cli")
    parser.add_argument("--scope", default="all", choices=("all", "service"))
    parser.add_argument("--vibe-path")
    parser.add_argument("--prepare-show-runtime", action="store_true")
    parser.add_argument("--offline-action", default=None, choices=sorted(_ALLOWED_OFFLINE_ACTIONS))
    parser.add_argument("--program", help="start this program layer, or 'sealed', instead of the one that runs")
    # A released scheduler can replace the package before launching this parser.
    # Accept its retired rollback argv so the normal restart still runs, but do
    # not carry any of these values into job state or behavior.
    parser.add_argument("--rollback-to", help=argparse.SUPPRESS)
    parser.add_argument("--rollback-package", help=argparse.SUPPRESS)
    parser.add_argument("--rollback-memory-package", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--rollback-memory-version", help=argparse.SUPPRESS)
    parser.add_argument("--rollback-python", help=argparse.SUPPRESS)
    parser.add_argument("--rollback-main", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    run_kwargs = {
        "job_id": args.job_id,
        "delay_seconds": max(0.0, args.delay_seconds),
        "vibe_path": args.vibe_path,
        "trigger": args.trigger,
        "scope": args.scope,
        "prepare_show_runtime": args.prepare_show_runtime,
    }
    if args.offline_action is not None:
        run_kwargs["offline_action"] = args.offline_action
    if args.program is None:
        return _run_restart_job(**run_kwargs)
    # This job runs the program that is being left, and stays that program to
    # its end: whatever the new one turns out to be, the way back is known code.
    switch = ProgramSwitch(args.program, why=args.trigger)
    code = _or_failed(_run_restart_job, **run_kwargs, switch=switch)
    if code == 0:
        return 0
    if not switch.go_back():
        return code  # Nothing had been stopped; the program that ran still does.
    # The pointer never left that program, so an ordinary restart brings it back.
    back = {**run_kwargs, "delay_seconds": 0.0, "trigger": "program-layer-back", "back_to": switch.came_from}
    if _or_failed(_run_restart_job, **back):
        _start_afresh()
    return code


def _or_failed(job: Callable[..., int], **arguments: object) -> int:
    """The job's code; one that breaks down has failed, and Avibe still has to be started again."""

    try:
        return job(**arguments)
    except Exception:  # noqa: BLE001
        logger.exception("A change of program broke down")
        return 1


def _start_afresh() -> None:
    """The last way back, when this job could not start its own program again.

    That program's files may be what is missing, and then this process cannot
    even import what a start needs. A new interpreter gets a program that is
    whole from the loader, at worst the sealed one.
    """

    command = [sys.executable, "-I", "-B", "-m", "vibe", "start", "--no-open-browser"]
    try:
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, check=False)
    except (OSError, subprocess.SubprocessError):
        logger.exception("Avibe could not be started afresh")


if __name__ == "__main__":
    raise SystemExit(main())
