"""Share the supervisor's atomic restart publication with scheduled admission."""

from __future__ import annotations

from vibe import runtime
from vibe.upgrade import restart_record_is_pending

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
    if restart_record_is_pending(job, path) or version != _status_version():
        return None
    # A stale seed can be a transient failure reading a live supervisor's
    # identity. Don't grant future admissions on that observation.
    if job.get("state") not in ("scheduled", "running"):
        _terminal_status = version
    return version


def scheduled_restart_pending() -> bool:
    return restart_may_be_pending(check_restart_owner())
