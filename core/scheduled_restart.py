"""Share the supervisor's atomic restart publication with scheduled admission."""

from __future__ import annotations

from functools import cache
import os
from pathlib import Path
import stat
import time
from typing import Literal

from vibe import runtime, upgrade
from vibe.launcher_path import CURRENT_VIBE_EXECUTABLE_ENV

# Delivery claims can run inside a synchronous writer. Check only the fixed
# status file's identity there, never read JSON or probe a process. A new
# publication is closed until an off-loop owner has checked that exact file.
StatusVersion = tuple[int, ...]
_terminal_status: StatusVersion | None = None


def _status_version() -> StatusVersion | None:
    try:
        stat = runtime.get_restart_status_path().stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size


def restart_may_be_pending(checked: StatusVersion | None = None) -> bool:
    version = _status_version()
    return version is not None and version not in (checked, _terminal_status)


def check_restart_owner() -> StatusVersion | None:
    """Off-loop only. Return a cleared version for this admission, if any."""
    global _terminal_status
    version = _status_version()
    if version is None or version == _terminal_status:
        return version
    path = runtime.get_restart_status_path()
    job = runtime.read_json(path)
    if not isinstance(job, dict):
        # An unreadable publication gets the same grace as a pid-less seed.
        job = {"state": "scheduled"}
    if upgrade.restart_record_is_pending(job, path) or version != _status_version():
        return None
    # A stale seed can be a transient failure reading a live supervisor's
    # identity. Don't grant future admissions on that observation.
    if job.get("state") not in ("scheduled", "running"):
        _terminal_status = version
    return version


def scheduled_restart_pending() -> bool:
    return restart_may_be_pending(check_restart_owner())


# The service's generation is fixed for its lifetime. Never cache the launcher
# target, search PATH, or scan other installations on the scheduler's hot path.
_running_generation = cache(upgrade.current_generation)


def scheduled_clock_hold() -> Literal["restart", "update"] | None:
    """Off-loop only. Only a published restart warrants a restart warning."""
    if scheduled_restart_pending():
        return "restart"
    launcher = Path(os.environ.get(CURRENT_VIBE_EXECUTABLE_ENV, ""))
    if os.name != "posix" or upgrade.is_desktop_managed_runtime() or not launcher.is_absolute() or launcher.name != "vibe":
        return None
    try:
        running = _running_generation()
        if running is None or launcher.is_relative_to(running.parent):
            return None
        # POSIX activation replaces the stable symlink, not the exported
        # script (which can be much older and is itself often a symlink).
        link = launcher.lstat()
        if not stat.S_ISLNK(link.st_mode) or not 0 <= time.time() - link.st_mtime < upgrade.RESTART_PENDING_GRACE_SECONDS:
            return None
        target = launcher.readlink()
        generation = target.parent.parent
        if generation.parent != running.parent or generation == running or generation.name == "..":
            return None
        if target == generation / "bin" / "vibe" and target.is_file() and os.access(target, os.R_OK | os.X_OK):
            return "update"
    except (OSError, RuntimeError):
        pass  # Unknown installation or unreadable switch: ordinary admission.
    return None
