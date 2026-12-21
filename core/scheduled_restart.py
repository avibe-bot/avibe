"""Share the supervisor's atomic restart publication with scheduled admission."""

from __future__ import annotations

from vibe import runtime
from vibe.upgrade import restart_record_is_pending

# Delivery claims can run inside a synchronous writer. Check only the fixed
# status file's identity there, never read JSON or probe a process. A new
# publication is closed until an off-loop owner has checked that exact file.
_clear_status: tuple[int, ...] | None = None


def _status_version() -> tuple[int, ...] | None:
    try:
        stat = runtime.get_restart_status_path().stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size


def restart_may_be_pending() -> bool:
    version = _status_version()
    return version is not None and version != _clear_status


def scheduled_restart_pending() -> bool:
    """Off-loop only. A cancelled/failed/stale restart reopens ordinary queues."""
    global _clear_status
    version = _status_version()
    if version is None or version == _clear_status:
        return False
    path = runtime.get_restart_status_path()
    job = runtime.read_json(path)
    if not isinstance(job, dict):
        # As for a seed without a pid, an unreadable publication can only
        # hold admission for the supervisor's bounded verification grace.
        job = {"state": "scheduled"}
    if restart_record_is_pending(job, path) or version != _status_version():
        return True
    # A stale owner must also release synchronous Delivery claims. A new
    # supervisor must publish a new file to acquire this boundary again.
    _clear_status = version
    return False
