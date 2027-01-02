from __future__ import annotations

import calendar
import errno
import getpass
import ipaddress
import json
import logging
import os
import re
import signal
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, Callable, NamedTuple

import psutil

from config import paths
from config.atomic_io import open_snapshot, read_snapshot, replace_snapshot, write_atomic
from core import device_channel_release
from core.process_isolation import (
    PROCESS_HOME_ENV,
    PROCESS_IDENTITY_ENV,
    fingerprint_process_marker,
    isolated_subprocess_kwargs,
    processes_carrying_marker,
    stamp_process_home,
)
from vibe.log_sink import RUNTIME_LOG_MAX_BYTES, RUNTIME_LOG_RETAIN_BYTES
from vibe.login_path import runtime_environment

if TYPE_CHECKING:
    from config.v2_config import V2Config
    from core.daemon_pool import DaemonPool
    from vibe import switch_proof
    from vibe.service_prewarm import ACK_FD_ENV, GO_FD_ENV, ServicePrewarm

_LAZY_EXPORTS = {
    "V2Config": ("config.v2_config", "V2Config"),
    "DaemonPool": ("core.daemon_pool", "DaemonPool"),
    "switch_proof": ("vibe.switch_proof", None),
    "ACK_FD_ENV": ("vibe.service_prewarm", "ACK_FD_ENV"),
    "GO_FD_ENV": ("vibe.service_prewarm", "GO_FD_ENV"),
    "ServicePrewarm": ("vibe.service_prewarm", "ServicePrewarm"),
}


def __getattr__(name: str):
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = spec
    import importlib

    module = importlib.import_module(module_name)
    value = module if attr_name is None else getattr(module, attr_name)
    globals()[name] = value
    return value


logger = logging.getLogger(__name__)
SHUTDOWN_INTENT_TTL_SECONDS = 30
SHUTDOWN_INTENT_ENV = "VIBE_REQUIRE_SHUTDOWN_INTENT"
SERVICE_LOCK_READY_TIMEOUT_SECONDS = 5.0
SERVICE_SLOW_START_TIMEOUT_SECONDS = 120.0
# Database preparation can legitimately exceed the ordinary startup budget.
# Bound even a live but stuck migrator; never infer readiness from this phase.
SERVICE_MIGRATION_TIMEOUT_SECONDS = 30 * 60.0

#: The service takes the lock before it migrates the database and builds its
#: controller, because both of those have to be done under the exclusion the lock
#: provides. So the lock marks the START of startup, not the end of it, and the
#: record it writes says which of the two the holder has reached. Anything asking
#: "is this instance up" has to wait for the second one: a migration that fails
#: kills the holder, and a watcher that stopped at the lock has already recorded
#: a success by then.
SERVICE_PHASE_STARTING = "starting"
SERVICE_PHASE_MIGRATING = "migrating"
SERVICE_PHASE_RUNNING = "running"

#: Why the last service start ended before it was up, when the service itself
#: knows. The service records it just before exiting; whoever started it, and
#: ``vibe status``, report this sentence instead of "the process exited".
SERVICE_START_FAILURE_DATABASE_DISK_FULL = "database_disk_full"
SERVICE_START_FAILURE_NATIVE_LEASE_UNSAFE = "native_lease_unsafe"
SERVICE_START_FAILURE_INTERRUPTED_FIRST_START = "interrupted_first_start"
#: ``vibe status`` while the service backs up, migrates or validates the database.
DATABASE_MIGRATING_DETAIL = (
    "Updating the Avibe database. This can take a few minutes on a large database; don't stop Avibe."
)
#: CLI copy (English only, per the CLI rule). "Nothing was changed" is said only
#: when the migration verified its rollback.
DATABASE_DISK_FULL_DETAIL = (
    "Avibe couldn't update its database because the disk is full. Nothing was changed. "
    "Free some space on the disk that holds your Avibe data, then start Avibe again."
)
DATABASE_DISK_FULL_UNCONFIRMED_DETAIL = (
    "Avibe couldn't update its database because the disk is full. "
    "Free some space on the disk that holds your Avibe data, then start Avibe again."
)
INTERRUPTED_FIRST_START_DETAIL_TEMPLATE = (
    "The first start was cut off. The database is still empty, so nothing is lost. "
    "Move this file somewhere else, then start Avibe again: {path}"
)


@dataclass(frozen=True)
class ServiceLaunch:
    pid: int
    writer_start: str | None
    since: float


@dataclass
class ProcessStartInfo:
    pid: int | None = None
    reused: bool = False
    launch: ServiceLaunch | None = None
    answers: bool | None = None

    def capture(self, pid: int, *, reused: bool) -> int:
        self.pid = pid
        self.reused = reused
        return pid


def get_package_root() -> Path:
    """Get the root directory of the vibe package."""
    return Path(__file__).resolve().parent


def get_project_root() -> Path:
    """Get the project root directory (for development mode)."""
    return Path(__file__).resolve().parents[1]


def get_ui_dist_path() -> Path:
    """Get the path to UI dist directory."""
    # First check if we're in development mode (ui/dist exists at project root)
    project_root = get_project_root()
    dev_ui_path = project_root / "ui" / "dist"
    if dev_ui_path.exists():
        return dev_ui_path

    # Then check if UI is bundled with the package
    package_ui_path = get_package_root() / "ui" / "dist"
    if package_ui_path.exists():
        return package_ui_path

    # Fallback to development path
    return dev_ui_path


def get_service_main_path() -> Path:
    """Get the path to the main service entry point."""
    # First check if we're in development mode (main.py exists at project root)
    project_root = get_project_root()
    dev_main_path = project_root / "main.py"
    if dev_main_path.exists():
        return dev_main_path

    # Then check if service_main.py is bundled with the package
    package_main_path = get_package_root() / "service_main.py"
    if package_main_path.exists():
        return package_main_path

    # Fallback to development path
    return dev_main_path


class ServiceLauncher(NamedTuple):
    """The install that a service or UI process should be started from.

    One value rather than an ambient fact, because there is exactly one case
    where the answer is not "this process" and it is the case that matters: a
    rollback that crosses the `vibe-remote` -> `avibe-os` tool rename reinstalls
    into a different directory than the one the rolling-back process is running
    out of. Every spawn site read `sys.executable` for itself, so the reinstall
    succeeded and the failed release was started again -- twice over, since the
    service and the UI each read it separately and would otherwise have to be
    fixed separately, and a third spawn site would have to be found and fixed
    again.

    The interpreter and the entry point travel together because they are one
    install. Pairing an interpreter with another install's entry point runs the
    replaced release's code under the replacement's imports, which is neither
    generation and is the failure this exists to avoid.
    """

    python: str
    main: str


def current_service_launcher() -> ServiceLauncher:
    """The install THIS process is running from.

    The default for every spawn, so nothing changes for the ordinary restart:
    the interpreter that is running is the one that should run the next
    generation. Only a rollback overrides it, and only because by then this
    process is no longer the install being started.
    """

    return ServiceLauncher(python=sys.executable, main=str(get_service_main_path()))


def get_working_dir() -> Path:
    """Get the working directory for subprocess execution."""
    # In development mode, use project root
    project_root = get_project_root()
    if (project_root / "main.py").exists():
        return project_root

    # In installed mode, use package root
    return get_package_root()


ROOT_DIR = get_project_root()  # For backward compatibility
MAIN_PATH = get_service_main_path()
_SERVICE_LOCK = threading.Lock()
_SERVICE_INSTANCE_LOCK_HANDLE = None
_SERVICE_INSTANCE_LOCK_OWNER_PID: int | None = None
_lease_probes = None


def _get_lease_probes():
    global _lease_probes
    if _lease_probes is None:
        pool_cls = sys.modules[__name__].DaemonPool
        _lease_probes = pool_cls[bool](4, thread_name_prefix='lease-probe')
    return _lease_probes
_DIRECT_BACKUP_AT_START = None  # (lifetime-lock handle, physical path, in-memory edge, first readiness)
_PENDING_SQLITE_BACKUP_READINESS: tuple[Path, str, tuple[str, ...], datetime] | None = None
_SERVICE_START_PROCESSES: dict[int, subprocess.Popen] = {}
_LAST_UI_PROBE_TIMED_OUT = threading.local()
# /ready can spend up to two seconds in the Controller health probe.
UI_ADOPTION_PROBE_TIMEOUT_SECONDS = 3.0
# Preserve the desktop host's DEFAULT_PROBE_TIMEOUT when Python owns the wait.
DESKTOP_READY_PROBE_TIMEOUT_SECONDS = 5.0


def _rounded_seconds(seconds: float) -> float:
    return round(max(0.0, seconds), 3)


MAINTENANCE_LOCK_HELD = "maintenance_lock_held"


def offline_maintenance_holds_service_lock() -> bool:
    """Offline maintenance holds *both* the UI startup gate and the raw service lock."""
    from storage.lock import probe_lock_holder

    if probe_lock_holder(paths.get_runtime_dir() / "ui-start.lock") != "held":
        return False
    try:
        with get_service_lock_path().open("r+", encoding="utf-8") as lock_file:
            if _take_service_lock(lock_file):
                _unlock_file(lock_file)
                return False
            # Older services can have a pid but no verifiable start token. A
            # live recorded pid is not positive evidence of offline maintenance.
            pid = _lock_file_pid(lock_file)
            return not pid or not pid_alive(pid)
    except OSError:
        # No lock file, or a probe that itself failed: not a maintenance signal.
        return False


class ServiceAlreadyRunningError(RuntimeError):
    def __init__(self, *, lock_path: Path, holder_pid: int | None = None):
        self.lock_path = lock_path
        self.holder_pid = holder_pid
        detail = f"Vibe service is already running for this data directory: {lock_path}"
        if holder_pid:
            detail = f"{detail} (pid={holder_pid})"
        super().__init__(detail)


def ensure_dirs():
    from storage.dev_state_guard import guard_source_checkout_default_state_bootstrap

    guard_source_checkout_default_state_bootstrap()
    paths.ensure_data_dirs()


def ensure_config():
    from storage.dev_state_guard import guard_source_checkout_default_state_bootstrap

    guard_source_checkout_default_state_bootstrap()
    config_path = paths.get_config_path()
    from config.v2_config import config_file_lock
    from core.services import settings as settings_service

    # Create-if-absent under the cross-process file lock (#1458 stage
    # ③): the existence check and the seeding save are one atomic step,
    # so a first-run default snapshot cannot overwrite an initial
    # settings save another process completed between a lock-free check
    # and the write.
    with config_file_lock(config_path):
        if not config_path.exists():
            # The same first-run shape the CLI seeds, whichever process starts first.
            settings_service.default_config().save(config_path)
    return sys.modules[__name__].V2Config.load(config_path)


def _service_start_failure_path() -> Path:
    return paths.get_runtime_dir() / "service-start-failure.json"


def record_service_start_failure(
    code: str,
    *,
    rollback_confirmed: bool | None = None,
    startup_refusal: dict | None = None,
    path: str | None = None,
) -> None:
    """Called by the service itself, on its way out of a startup it could not finish."""

    try:
        write_json(_service_start_failure_path(), {
            "pid": os.getpid(),
            "code": code,
            **({"rollback_confirmed": rollback_confirmed} if rollback_confirmed is not None else {}),
            **({"startup_refusal": startup_refusal} if startup_refusal is not None else {}),
            **({"path": path} if path is not None else {}),
            "recorded_at": time.time(),
        })
    except Exception:
        logger.warning("Could not record the service start failure", exc_info=True)


def clear_service_start_failure() -> None:
    try:
        _service_start_failure_path().unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not clear the service start failure record", exc_info=True)


def space_refusal_detail(refusal: dict, language: str = "en") -> str:
    from vibe.i18n import t

    tenths = (refusal["need_bytes"] + 99_999_999) // 100_000_000
    key = "storage.startup.insufficientSpaceUnchanged" if refusal["nothing_changed"] else "storage.startup.insufficientSpace"
    return t(key, language, need=f"{tenths // 10}.{tenths % 10} GB", path=refusal["path"])


def native_lease_unsafe_detail(path: str, language: str = "en") -> str:
    from vibe.i18n import t

    if os.name == "nt":
        clean = path.rstrip("\\/")
        escaped = re.sub(r"['\u2018\u2019\u201a\u201b]", lambda match: match.group(0) * 2, clean)
        inspect_cmd = f"Get-Item -LiteralPath '{escaped}' -Force"
        key = "storage.startup.nativeLeaseUnsafeWindows"
    else:
        clean = path.rstrip("/")
        inspect_cmd = f"ls -ld {shlex.quote(clean)}"
        key = "storage.startup.nativeLeaseUnsafe"
    return t(key, language, inspect_cmd=inspect_cmd)


def service_start_failure(
    pid: int | None = None,
    *,
    since: float | None = None,
    language: str = "en",
) -> dict | None:
    """The recorded failure with its user-facing ``detail``.

    ``pid`` limits it to that service process; ``since`` to a start made at or
    after that wall-clock time, for a caller that cannot name the process.
    """

    record = read_json(_service_start_failure_path())
    if not isinstance(record, dict):
        return None
    if pid is not None and record.get("pid") != pid:
        return None
    recorded_at = record.get("recorded_at")
    if since is not None and not (isinstance(recorded_at, (int, float)) and recorded_at >= since):
        return None
    if record.get("code") == "insufficient_disk_space":
        refusal = record.get("startup_refusal")
        if not isinstance(refusal, dict) or refusal.get("kind") != record["code"]:
            return None
        need = refusal.get("need_bytes")
        path = refusal.get("path")
        unchanged = refusal.get("nothing_changed")
        if type(need) is not int or need <= 0 or not isinstance(path, str) or not path or type(unchanged) is not bool:
            return None
        return {**record, "detail": space_refusal_detail(refusal, language), "receipt_reason": "runtime_not_ready"}
    if record.get("code") == SERVICE_START_FAILURE_NATIVE_LEASE_UNSAFE:
        path = record.get("path")
        directory = paths.get_state_dir() / "native-takeover"
        if not isinstance(path, str) or not path.isprintable():
            return None
        candidate = Path(path)
        if candidate != directory and not (candidate.parent == directory and re.fullmatch(r"[a-z0-9_-]+\.lock", candidate.name)):
            return None
        return {
            **record,
            "detail": native_lease_unsafe_detail(path, language),
            "receipt_reason": "runtime_not_ready",
        }
    if record.get("code") == SERVICE_START_FAILURE_INTERRUPTED_FIRST_START:
        path = record.get("path")
        if not isinstance(path, str) or not path:
            return None
        return {
            **record,
            "detail": INTERRUPTED_FIRST_START_DETAIL_TEMPLATE.format(path=path),
            "receipt_reason": "runtime_not_ready",
        }
    if record.get("code") != SERVICE_START_FAILURE_DATABASE_DISK_FULL:
        return None
    confirmed = record.get("rollback_confirmed") is True
    detail = DATABASE_DISK_FULL_DETAIL if confirmed else DATABASE_DISK_FULL_UNCONFIRMED_DETAIL
    reason = "database_disk_full" if confirmed else "database_disk_full_unconfirmed"
    # ``receipt_reason`` is the Desktop startup receipt's spelling of the same outcome.
    return {**record, "detail": detail, "receipt_reason": reason}


def service_exited_detail(pid: int | None) -> str:
    """What to say about a service that exited before it was up."""

    failure = service_start_failure(pid)
    return failure["detail"] if failure else "service process exited before startup completed"


def write_json(path, payload):
    # ``write_atomic`` owns the swap so a concurrent reader never sees a
    # half-written file. The regression supervisor polls status files (e.g.
    # restart_status.json) while restart jobs rewrite them, and a partial read
    # would otherwise surface as None and be misread as "no restart in
    # progress". Its per-call unique temp name is what makes that safe here:
    # several threads in this process can write the same status path at once
    # (e.g. overlapping FastAPI control requests dispatched through a
    # threadpool), and a shared temp name would let one writer's os.replace
    # yank the file from under another.
    write_atomic(Path(path), json.dumps(payload, indent=2))


def read_json(path):
    if not path.exists():
        return None
    try:
        return json.loads(read_snapshot(path, encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        # Status files are best-effort: a partially written or corrupted
        # payload should not break write_status() or read_status().
        return None


def get_restart_status_path() -> Path:
    return paths.get_runtime_restart_status_path()


def get_storage_compact_result_path() -> Path:
    return paths.get_state_dir() / "storage_compact_result.json"


def service_credential_migration_ready() -> bool:
    """The lock owner is ready and its upgrade supervisor has finished confirming it.

    The supervisor seeds restart_status *before* spawning a successor and
    atomically writes succeeded only after wait_for_service_ready and the
    final runtime claim. Neither the update notification nor a timer is proof.
    A normal start has no outstanding restart to confirm.
    """
    if not current_process_owns_service_instance() or not service_instance_started(os.getpid()):
        return False
    return service_restart_confirmed(os.getpid())


def service_restart_confirmed(pid: int) -> bool:
    """Restart verdict for a service generation whose ownership the caller checked."""
    from vibe.restart_state import RestartState

    try:
        with open_snapshot(get_restart_status_path()) as source:
            modified = os.fstat(source.fileno()).st_mtime
            job = json.load(source)
        state = RestartState(job.get("state")) if isinstance(job, dict) else RestartState.UNKNOWN
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RecursionError):
        return False
    if state is RestartState.SUCCEEDED:
        return job.get("ok") is True
    if state.retention == "result":
        # A terminal failure from *before* this process was born is not a
        # rollback window on a later ordinary start. Never expire an in-flight
        # job on a clock, or excuse a failure from this boot.
        started = process_create_time(pid)
        return started is not None and modified < started
    return False


def get_service_lock_path() -> Path:
    return paths.get_runtime_service_lock_path()


def _lock_file_pid(lock_file) -> int | None:
    try:
        lock_file.seek(0)
        payload = json.loads(lock_file.read() or "{}")
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    pid = payload.get("pid") if isinstance(payload, dict) else None
    return pid if isinstance(pid, int) and pid > 0 else None


# The byte this file's lock lives on, on Windows only.
#
# Windows byte-range locks are mandatory and scoped to a HANDLE, not a process:
# an exclusive lock denies every other handle -- including a second handle this
# same process opens -- both read and write access to the locked range. This
# lock file is also the record naming its holder, so locking the bytes the
# record occupies hid that record for exactly as long as the lock meant
# anything, and every reader below treats an unreadable record as "nobody holds
# this". Locking past end-of-file is legal, costs no disk and does not extend
# the file, so a byte out here still names this file while leaving every byte
# anyone reads unlocked. It sits far beyond any record this writes.
#
# POSIX keeps its whole-file advisory ``flock``: it never denied a read, so it
# has no defect to fix and an installed base that must keep excluding today's
# releases.
_WINDOWS_LOCK_BYTE_OFFSET = 1 << 30


def _windows_lock_byte(lock_file, mode: int) -> None:
    """Take or drop the Windows lock byte, leaving the handle where it was.

    ``msvcrt.locking`` locks ``nbytes`` from the descriptor's CURRENT position,
    so the offset has to be applied to the raw descriptor -- a text handle
    cannot seek to an arbitrary byte. Restoring position 0 afterwards keeps the
    buffered handle coherent for the record write and read that follow.
    """

    import msvcrt

    os.lseek(lock_file.fileno(), _WINDOWS_LOCK_BYTE_OFFSET, os.SEEK_SET)
    try:
        msvcrt.locking(lock_file.fileno(), mode, 1)
    finally:
        lock_file.seek(0)


# What a non-blocking lock attempt fails with when another handle holds the lock.
_LOCK_HELD_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK} if os.name == "nt" else {errno.EAGAIN, errno.EWOULDBLOCK})


def _take_lock_file(lock_file) -> bool:
    """False when another handle holds the lock; raises ``OSError`` when the attempt itself failed."""

    try:
        if os.name == "nt":
            import msvcrt

            _windows_lock_byte(lock_file, msvcrt.LK_NBLCK)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in _LOCK_HELD_ERRNOS:
            return False
        raise
    return True


# How long a service lock that no live service holds may take to come free.
#
# Holding the lock is how a service says it is running, but it is not the only
# way the lock gets held. It cannot be tested without being taken -- a Windows
# byte-range lock has no other test -- so every check holds it for an instant,
# and `vibe start` checks it every 100 ms while it waits for the service it
# launched. A service whose single attempt landed in one of those instants
# took the check for another service and exited. A holder that is gone can
# also keep it a while: Windows releases a terminated process's locks only as
# its resources allow. Neither names a live process in the record, which a
# service writes the moment it takes the lock, so only that state is waited
# out, and only this long; a live holder is answered at once.
#
# Only a start or a stop waits: the service taking the lock, a launcher
# deciding whether one already runs, and `vibe stop` deciding whether anything
# still holds it. Every other check answers from a single attempt, because
# the service asks some of them on its event loop, where a wait stalls every
# turn and lane behind it.
_SERVICE_LOCK_SETTLE_SECONDS = 2.0
_SERVICE_LOCK_SETTLE_INTERVAL_SECONDS = 0.02


def _lock_file_names_live_holder(lock_file) -> bool:
    """Whether the record names a process that is running and is the one that wrote it.

    A record outlives its holder when a service is killed or the machine stops,
    and its pid can pass to an unrelated process. The holder's start token,
    written beside the pid, tells the two apart. A record without one, as an
    older release writes it, cannot be told apart and names no one: a holder
    that wrote it keeps the lock, and is refused once the wait runs out.
    """

    pid = _lock_file_pid(lock_file)
    if pid is None or not pid_alive(pid):
        return False
    try:
        lock_file.seek(0)
        start_token = json.loads(lock_file.read() or "{}").get("start_token")
    except (OSError, json.JSONDecodeError, TypeError, AttributeError):
        return False
    return isinstance(start_token, str) and process_start_token(pid) == start_token


def _take_service_lock(lock_file) -> bool:
    """Take the service lock unless a service holds it; raises ``OSError`` when an attempt itself failed.

    False when the record names a live holder, or when the lock stays held for
    ``_SERVICE_LOCK_SETTLE_SECONDS`` with none named.
    """

    deadline = time.monotonic() + _SERVICE_LOCK_SETTLE_SECONDS
    while not _take_lock_file(lock_file):
        if _lock_file_names_live_holder(lock_file) or time.monotonic() >= deadline:
            return False
        time.sleep(_SERVICE_LOCK_SETTLE_INTERVAL_SECONDS)
    return True


def _try_lock_file(lock_file, *, settle: bool = False) -> bool:
    try:
        return _take_service_lock(lock_file) if settle else _take_lock_file(lock_file)
    except OSError:
        return False


def _unlock_file(lock_file) -> None:
    if os.name == "nt":
        import msvcrt

        try:
            _windows_lock_byte(lock_file, msvcrt.LK_UNLCK)
        except OSError:
            logger.debug("Failed to unlock service instance lock", exc_info=True)
        return

    import fcntl

    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError:
        logger.debug("Failed to unlock service instance lock", exc_info=True)


def acquire_service_instance_lock() -> None:
    """Acquire the data-dir scoped service runtime lock for this process lifetime."""
    global _SERVICE_INSTANCE_LOCK_HANDLE, _SERVICE_INSTANCE_LOCK_OWNER_PID
    if _SERVICE_INSTANCE_LOCK_HANDLE is not None:
        return
    _SERVICE_INSTANCE_LOCK_HANDLE = _open_service_instance_lock()
    _SERVICE_INSTANCE_LOCK_OWNER_PID = os.getpid()


def _open_service_instance_lock():
    ensure_dirs()
    lock_path = get_service_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+", encoding="utf-8")
    if not _try_lock_file(lock_file, settle=True):
        holder_pid = _lock_file_pid(lock_file)
        lock_file.close()
        raise ServiceAlreadyRunningError(lock_path=lock_path, holder_pid=holder_pid)
    from storage import archive_wait

    previous = _last_service_record(lock_file)
    lock_file.archive_reader = archive_wait.begin_start(previous)
    if previous.get('reads_moved_remote_access') is not True:
        from vibe.system_secrets import begin_move_wait_anew

        begin_move_wait_anew()
    _write_service_instance_lock_record(lock_file, SERVICE_PHASE_STARTING)
    _write_runtime_pid(paths.get_runtime_pid_path(), os.getpid())
    lock_file.lease_lost = threading.Event()
    threading.Thread(target=_monitor_service_lock, args=(lock_file,), name='service-lock', daemon=True).start()
    paths.pin_service_home(lock_path.parent.parent)
    return lock_file


# Said of a home by the last version that ran in it, in the lock's record and after a clean stop in its place. An older
# version overwrites it with its own record and leaves an empty file.
def _reader_capabilities(lock_file) -> dict:
    return {'reads_moved_remote_access': True, 'reads_session_archive': getattr(lock_file, 'archive_reader', False)}


def _last_service_record(lock_file) -> dict:
    try:
        lock_file.seek(0)
        record = json.loads(lock_file.read() or "{}")
    except (OSError, ValueError, RecursionError):
        return {}
    return record if isinstance(record, dict) else {}


def _write_service_instance_lock_record(lock_file, phase: str) -> None:
    from vibe import __version__

    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(
        json.dumps(
            {
                "pid": os.getpid(),
                "instance_id": uuid.uuid4().hex,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "started_at": process_create_time(os.getpid()),
                "start_token": process_start_token(os.getpid()),
                "avibe_version": __version__,
                "phase": phase,
                "command": get_process_command(os.getpid()),
                **_reader_capabilities(lock_file),
            },
            indent=2,
        )
    )
    lock_file.flush()
    try:
        os.fsync(lock_file.fileno())
    except OSError:
        logger.debug("Failed to fsync service instance lock", exc_info=True)


_PREPARING_SERVICE_REGISTRY = ContextVar('preparing_service_registry', default=None)
_fresh_registry = threading.local()


@contextmanager
def preparing_fresh_registry(binding):
    """Only the synchronous creation under the registry migration lock owns the edge."""
    previous = getattr(_fresh_registry, 'binding', None)
    _fresh_registry.binding = (os.getpid(), binding)
    try:
        yield
    finally:
        _fresh_registry.binding = previous


def service_preparation_owns(path: Path) -> bool:
    """An existing registry can cross only during its service's preparation."""
    fresh = getattr(_fresh_registry, 'binding', None)
    if fresh is not None and fresh[0] == os.getpid() and fresh[1].path == path.resolve():
        fresh[1].check()
        return True
    prepared = _PREPARING_SERVICE_REGISTRY.get()
    return prepared is not None and prepared == path.resolve() and current_process_owns_service_instance()


_OFFLINE_REGISTRY = ContextVar('offline_registry', default=None)


def registry_upgrade_allowed(path: Path) -> bool:
    """Called under the migration lock for an existing, selected home."""
    offline = _OFFLINE_REGISTRY.get()
    if service_preparation_owns(path) or (
        offline and offline[:2] == (os.getpid(), path.resolve()) and not offline[2].closed
    ):
        return True
    available, _ = service_instance_lock_available()
    return available


def publish_database_step(step: str) -> None:
    """Never truncate the live lock record between revisions: waiters rely on its phase."""
    if _PREPARING_SERVICE_REGISTRY.get() is None:
        return
    record = read_service_instance_lock_record()
    if not record or record.get('pid') != os.getpid() or record.get('phase') != SERVICE_PHASE_MIGRATING:
        return
    try:
        write_json(paths.get_runtime_dir() / 'database-step.json', {
            'instance_id': record['instance_id'], 'step': step, 'started_ns': time.monotonic_ns(),
        })
    except OSError:
        logger.debug('Could not publish SQLite progress', exc_info=True)


def database_progress(pid: int) -> dict:
    record = read_service_instance_lock_record()
    if not record or record.get('pid') != pid or record.get('phase') != SERVICE_PHASE_MIGRATING:
        return {}
    try:
        progress = read_json(paths.get_runtime_dir() / 'database-step.json')
    except ValueError:
        return {}
    if not isinstance(progress, dict) or progress.get('instance_id') != record.get('instance_id'):
        return {}
    step, start = progress.get('step'), progress.get('started_ns')
    if (not isinstance(step, str) or not re.fullmatch(r'preparation|validation|[0-9]{8}_[0-9]{4}', step)
            or type(start) is not int or start < 0):
        return {}
    return {'step': step, 'elapsed_seconds': max(0, time.monotonic_ns() - start) // 1_000_000_000}


@contextmanager
def service_database_preparation():
    """Expose backup/migration/validation on the existing, process-owned record.

    No heartbeat thread: a live lock holder explicitly in this phase receives
    a bounded migration budget. A dead/reused PID or an abandoned record cannot
    extend startup. Preparation returning (or raising) clears the phase, so a
    later controller hang still has the ordinary startup timeout.
    """
    owned = current_process_owns_service_instance()
    if owned:
        _write_service_instance_lock_record(_SERVICE_INSTANCE_LOCK_HANDLE, SERVICE_PHASE_MIGRATING)
    token = _PREPARING_SERVICE_REGISTRY.set(paths.get_sqlite_state_path().resolve() if owned else None)
    try:
        publish_database_step('preparation')
        yield
    finally:
        _PREPARING_SERVICE_REGISTRY.reset(token)
        if owned and current_process_owns_service_instance():
            _write_service_instance_lock_record(_SERVICE_INSTANCE_LOCK_HANDLE, SERVICE_PHASE_STARTING)


def service_instance_migrating(pid: int) -> bool:
    record = read_service_instance_lock_record()
    return bool(
        record is not None
        and record.get("pid") == pid
        and record.get("phase") == SERVICE_PHASE_MIGRATING
        and isinstance(record.get("start_token"), str)
        and record["start_token"] == process_start_token(pid)
    )


def service_instance_running(pid: int) -> bool:
    """Verify a running record for a caller-proven live service lock holder."""
    record = read_service_instance_lock_record()
    if not record or record.get('pid') != pid or record.get('phase') != SERVICE_PHASE_RUNNING:
        return False
    # Older services omitted the field. A present but unreadable birth is not
    # a legacy record and cannot excuse a migration lock.
    if 'start_token' not in record:
        return True
    token = record['start_token']
    return isinstance(token, str) and token == process_start_token(pid)


def database_migration_in_progress(db_path: Path | None = None) -> bool:
    """Nonblocking UI admission, including migrations without a service owner."""
    return database_migration_observation(db_path) is not False


def database_migration_observation(db_path: Path | None = None) -> bool | None:
    """Unknown blocks SQLite admission but is not evidence of a phase change."""
    from storage.lock import migration_lock_busy, migration_lock_state

    try:
        target = db_path or paths.get_sqlite_state_path()
        if db_path is not None and target.resolve() != paths.get_sqlite_state_path().resolve():
            return migration_lock_busy(target)
        # Avoid a PID/ownership probe on every ordinary HTTP request. Never
        # trust a stale phase alone: check both live ownership and process birth.
        record = read_service_instance_lock_record()
        if record and record.get('phase') == SERVICE_PHASE_MIGRATING:
            holder = resolve_service_owner_pid(include_starting=False)
            if holder is not None and service_instance_migrating(holder):
                return True
        state = migration_lock_state(target)
        if state != 'held':
            return None if state == 'unknown' else False
        # A running service excludes upgrades and offline restores, but its
        # backup pruning and expiry also take this lock.
        holder = resolve_service_owner_pid(include_starting=False)
        return holder is None or not service_instance_running(holder)
    except OSError:
        return None  # An unreadable lock is not permission to enter SQLite.


def mark_service_instance_started() -> None:
    """Record that this service is past startup and into its normal life.

    Called once the database is migrated and the controller is built -- the last
    point at which a new release can still fail structurally, and so the first
    point at which "the upgrade worked" is a statement about anything. Whoever
    started this process is waiting on exactly this write; until it lands, a
    watcher only knows the lock was taken.

    Rewrites the record through the handle that holds the lock, so the fact and
    the lock cannot come apart: the kernel drops the lock when this process dies,
    taking the claim with it.
    """

    lock_file = _SERVICE_INSTANCE_LOCK_HANDLE
    if lock_file is None:
        return
    _write_service_instance_lock_record(lock_file, SERVICE_PHASE_RUNNING)
    # A start that got this far supersedes the last one's failure.
    clear_service_start_failure()
    global _PENDING_SQLITE_BACKUP_READINESS
    try:
        from storage.importer import validated_sqlite_backup_attempt
        from storage.migrations import _script_directory, alembic_config, preflight_database

        target = paths.get_sqlite_state_path()
        attempt = validated_sqlite_backup_attempt(target)
        if attempt is not None and _PENDING_SQLITE_BACKUP_READINESS is None:
            cfg = alembic_config(target)
            decision = preflight_database(target, cfg=cfg, read_only=True)
            graph = _script_directory(cfg)
            expected = frozenset(rev.revision for rev in graph.get_revisions(decision.effective_revision))
            if decision.compatible_open or expected != decision.stored_revisions:
                return  # Never activate an expiry clock for an uncompleted or unknown graph.
            _PENDING_SQLITE_BACKUP_READINESS = (
                target,
                attempt,
                tuple(sorted(expected)),
                datetime.now(timezone.utc),
            )
        confirm_pending_sqlite_backup_readiness()
    except Exception:
        # Missing expiry evidence retains the bounded rollback window. Optional
        # maintenance must not turn an otherwise ready service into a failed one.
        logger.warning("Could not confirm SQLite backup expiry readiness; retaining backups", exc_info=True)


def remember_direct_backup_edge(path, edge):
    global _DIRECT_BACKUP_AT_START
    if service_preparation_owns(path) and _DIRECT_BACKUP_AT_START is None:
        _DIRECT_BACKUP_AT_START = (_SERVICE_INSTANCE_LOCK_HANDLE, path.resolve(), edge, None)


def confirm_pending_sqlite_backup_readiness() -> None:
    """Retry only this service's observed readiness, preserving its original clock."""
    global _PENDING_SQLITE_BACKUP_READINESS, _DIRECT_BACKUP_AT_START
    if not current_process_owns_service_instance() or not service_instance_started(os.getpid()):
        return
    if _DIRECT_BACKUP_AT_START is not None:
        handle, path, edge, ready_at = _DIRECT_BACKUP_AT_START
        from storage.lock import MigrationLockTimeout
        # Consume the start's witness before inspecting disk. Only a busy lock,
        # before any proof was read, permits retry at the original readiness time.
        _DIRECT_BACKUP_AT_START = None
        if handle is _SERVICE_INSTANCE_LOCK_HANDLE and path == paths.get_sqlite_state_path().resolve():
            from storage.backups import confirm_direct_backup_readiness
            ready_at = ready_at or datetime.now(timezone.utc)
            try:
                confirm_direct_backup_readiness(path, edge, ready_at)
            except MigrationLockTimeout:
                if handle is _SERVICE_INSTANCE_LOCK_HANDLE:
                    _DIRECT_BACKUP_AT_START = (handle, path, edge, ready_at)
                raise
        return
    pending = _PENDING_SQLITE_BACKUP_READINESS
    if pending is None:
        return
    from storage.backups import confirm_sqlite_backup_readiness

    target, attempt, revisions, ready_at = pending
    confirm_sqlite_backup_readiness(
        target, attempt_id=attempt, expected_revisions=revisions, now=ready_at
    )
    # A busy lock raises and keeps the pending event. A false result means this
    # exact attempt is no longer eligible; never adopt another process's attempt.
    if _PENDING_SQLITE_BACKUP_READINESS is pending:
        _PENDING_SQLITE_BACKUP_READINESS = None


def read_service_instance_lock_record() -> dict | None:
    """The service lock record as written by its holder, or None if unreadable."""
    try:
        payload = json.loads(get_service_lock_path().read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def service_instance_started(pid: int) -> bool:
    """Whether the service running as ``pid`` has reported it finished starting.

    Keyed on the pid, because the record is the one thing here the holder does not
    write atomically with the lock: between taking the lock and rewriting the
    record, the file still holds whatever the PREVIOUS holder last said, and that
    is a finished startup. The previous holder's pid is in it too, so requiring
    the two to agree is what keeps a departed instance's record from answering for
    this one.

    A release that predates the phase distinction wrote ``running`` when it took
    the lock, so it reads as started immediately. That is the behavior this
    replaced, kept deliberately: it is what a rollback target on an older version
    can offer, and demanding a write it will never make would turn every rollback
    into a reported failure.
    """

    record = read_service_instance_lock_record()
    if record is None:
        return False
    return record.get("pid") == pid and record.get("phase") == SERVICE_PHASE_RUNNING


def running_service_version() -> str | None:
    """The started controller's own version, never the reading UI or CLI's."""
    available, pid = service_instance_lock_available()
    if available or not pid:
        return None
    record = read_service_instance_lock_record() or {}
    if record.get("pid") != pid or record.get("phase") != SERVICE_PHASE_RUNNING:
        return None
    token, version = record.get("start_token"), record.get("avibe_version")
    if token and token == process_start_token(pid) and isinstance(version, str):
        return version
    return None


def service_instance_still_starting(pid: int) -> bool:
    """Whether ``pid``'s own record says it is still on its way up.

    The mirror of :func:`service_instance_started`, and deliberately not its
    negation. That one asks whether a new generation PROVED it works, so a
    missing or unreadable record has to count as no proof. This one is read by
    everything that reports a state word to a human, where the same absence means
    only that nothing here knows -- and answering ``starting`` on no evidence
    would leave a service whose lock record was lost looking stuck forever.

    So only the holder's own record, naming this pid and this phase, moves the
    word off ``running``. Anything less says what it has always said.
    """

    record = read_service_instance_lock_record()
    if record is None:
        return False
    return record.get("pid") == pid and record.get("phase") in {SERVICE_PHASE_STARTING, SERVICE_PHASE_MIGRATING}


class _BorrowedServiceHandle:
    """First published already pinned. Never promote a previously exposed handle."""

    def __init__(self, file):
        self.file = file
        self.token = object()
        self.owner = (os.getpid(), threading.current_thread())

    def __getattr__(self, name):
        # Existing readiness/phase reporting still writes the actual held file.
        if name in {'fileno', 'seek', 'truncate', 'write', 'flush'}:
            return getattr(self.file, name)
        raise AttributeError(name)


@contextmanager
def borrow_service_instance_lock():
    """Acquire a fresh, already-borrowed service generation for the handoff.

    At scope exit the same locked descriptor becomes the ordinary lifetime
    handle; the caller owns normal final teardown. No unlock/relock or mutex.
    A service already started the ordinary way cannot be upgraded in place.
    """
    global _SERVICE_INSTANCE_LOCK_HANDLE, _SERVICE_INSTANCE_LOCK_OWNER_PID
    if _SERVICE_INSTANCE_LOCK_HANDLE is not None:
        raise RuntimeError('cutover requires a fresh service acquisition')
    pinned = _BorrowedServiceHandle(_open_service_instance_lock())
    _SERVICE_INSTANCE_LOCK_OWNER_PID = os.getpid()
    _SERVICE_INSTANCE_LOCK_HANDLE = pinned
    try:
        yield pinned.token
    finally:
        if pinned.owner != (os.getpid(), threading.current_thread()) or _SERVICE_INSTANCE_LOCK_HANDLE is not pinned:
            raise RuntimeError('only the service borrower may end its scope')
        _SERVICE_INSTANCE_LOCK_HANDLE = pinned.file


def service_borrow_is_live(token: object) -> bool:
    handle = _SERVICE_INSTANCE_LOCK_HANDLE
    return (type(handle) is _BorrowedServiceHandle and handle.token is token
            and handle.owner == (os.getpid(), threading.current_thread()) and current_process_owns_service_instance())


def release_service_instance_lock(*, verify_owner: bool = False) -> None:
    global _SERVICE_INSTANCE_LOCK_HANDLE, _SERVICE_INSTANCE_LOCK_OWNER_PID, _PENDING_SQLITE_BACKUP_READINESS
    global _DIRECT_BACKUP_AT_START
    lock_file = _SERVICE_INSTANCE_LOCK_HANDLE
    # Test the very object this call would release. There is no mutable
    # borrow flag to race: ordinary handles are never promoted in place.
    if type(lock_file) is _BorrowedServiceHandle:
        raise RuntimeError('service lifetime lock is borrowed')
    _DIRECT_BACKUP_AT_START = None
    _PENDING_SQLITE_BACKUP_READINESS = None
    if lock_file is None:
        return
    remove_records = not verify_owner or current_process_owns_service_instance()
    _SERVICE_INSTANCE_LOCK_HANDLE = None
    _SERVICE_INSTANCE_LOCK_OWNER_PID = None
    lock_file.lease_lost.set()
    try:
        if not remove_records:
            # The pathname may already belong to a successor. Close only our
            # original descriptor; neither of the current records is ours.
            return
        try:
            paths.get_runtime_pid_path().unlink(missing_ok=True)
        except OSError:
            logger.debug("Failed to remove service pid file while releasing lock", exc_info=True)
        try:
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(json.dumps(_reader_capabilities(lock_file)))
            lock_file.flush()
        except OSError:
            logger.debug("Failed to clear service instance lock", exc_info=True)
        _unlock_file(lock_file)
    finally:
        paths.pin_service_home(None)
        lock_file.close()


def service_instance_lock_available(*, settle: bool = False) -> tuple[bool, int | None]:
    """Return whether the data-dir scoped service lock can be acquired.

    ``settle`` is for a caller deciding whether to start a service; see
    ``_SERVICE_LOCK_SETTLE_SECONDS``. It may wait, so nothing on an event loop
    passes it.
    """
    ensure_dirs()
    lock_path = get_service_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+", encoding="utf-8")
    try:
        if _try_lock_file(lock_file, settle=settle):
            _unlock_file(lock_file)
            return True, None
        return False, _lock_file_pid(lock_file)
    finally:
        lock_file.close()


def service_lock_holder_pid() -> int | None:
    available, holder_pid = service_instance_lock_available()
    if available:
        return None
    return holder_pid


def _monitor_service_lock(file) -> None:
    # No expiry on a slow disk. A late answer belongs only to this descriptor.
    while not file.lease_lost.wait(1):
        if not _same_service_lock(file):
            file.lease_lost.set()


def _same_service_lock(file) -> bool:
    try:
        return os.path.samestat(os.fstat(file.fileno()), os.stat(file.name))
    except (OSError, ValueError):
        return False


def current_process_owns_service_instance(*, cached: bool = False) -> bool:
    """Fresh by default. Only use cached for non-authorizing loop gates."""
    handle = _SERVICE_INSTANCE_LOCK_HANDLE
    if handle is None or _SERVICE_INSTANCE_LOCK_OWNER_PID != os.getpid():
        return False
    file = handle.file if type(handle) is _BorrowedServiceHandle else handle
    if cached:
        return not file.closed and not file.lease_lost.is_set()
    return _same_service_lock(file) and handle is _SERVICE_INSTANCE_LOCK_HANDLE


async def check_service_lease(live: Callable[[], bool]) -> bool:
    """Abandon only the admission read on stop, never an admitted operation."""
    import asyncio

    handle = _SERVICE_INSTANCE_LOCK_HANDLE
    if handle is not None and _SERVICE_INSTANCE_LOCK_OWNER_PID != os.getpid():
        return False  # An inherited pool has no live workers.
    probe = asyncio.wrap_future(_get_lease_probes().submit(current_process_owns_service_instance))
    try:
        while live() and handle is _SERVICE_INSTANCE_LOCK_HANDLE:
            if probe.done():
                return probe.result()
            await asyncio.wait((probe,), timeout=0.1)
        return False
    finally:
        probe.cancel()


def service_instance_lock_attached_to_process() -> bool:
    return _SERVICE_INSTANCE_LOCK_HANDLE is not None


def get_shutdown_intent_path() -> Path:
    return paths.get_runtime_dir() / "shutdown_intent.json"


def write_shutdown_intent(
    target_pid: int,
    *,
    signum: int = signal.SIGTERM,
    reason: str = "managed-stop",
) -> None:
    """Record a short-lived intent before sending a managed shutdown signal."""
    if not isinstance(target_pid, int) or target_pid <= 0:
        return
    payload = {
        "target_pid": target_pid,
        "signum": int(signum),
        "reason": reason,
        "created_at": time.time(),
        "sender_pid": os.getpid(),
        "sender_command": get_process_command(os.getpid()),
        "target_command": get_process_command(target_pid),
    }
    try:
        write_json(get_shutdown_intent_path(), payload)
        logger.info("Recorded managed shutdown intent: %s", payload)
    except OSError:
        logger.warning("Failed to write shutdown intent for pid=%s", target_pid, exc_info=True)


def consume_shutdown_intent(target_pid: int, signum: int = signal.SIGTERM) -> dict | None:
    """Return and remove a valid managed shutdown intent for this process."""
    path = get_shutdown_intent_path()
    payload = read_json(path)
    if not isinstance(payload, dict):
        return None
    try:
        age = time.time() - float(payload.get("created_at", 0))
        matches = (
            payload.get("target_pid") == target_pid
            and int(payload.get("signum", 0)) == int(signum)
            and 0 <= age <= SHUTDOWN_INTENT_TTL_SECONDS
        )
    except (TypeError, ValueError):
        matches = False
    if not matches:
        return None
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("Failed to remove consumed shutdown intent", exc_info=True)
    return payload


def shutdown_intent_required() -> bool:
    return os.environ.get(SHUTDOWN_INTENT_ENV, "").lower() in {"1", "true", "yes"}


def _pid_alive_windows(pid: int) -> bool:
    if pid <= 0:
        return False

    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        synchronize = 0x00100000
        query_limited_information = 0x1000
        still_active = 259

        handle = kernel32.OpenProcess(synchronize | query_limited_information, False, pid)
        if not handle:
            last_error = ctypes.get_last_error()
            # Access denied still means the process exists.
            if last_error == 5:
                return True
            return False

        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        logger.debug("Windows pid_alive probe failed for pid=%s", pid, exc_info=True)
        return False


def _terminate_process_windows(
    pid: int, timeout: float = 5, *, process: psutil.Process | None = None,
    verify: Callable[[], bool] | None = None,
) -> bool:
    if pid <= 0:
        return False

    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        synchronize = 0x00100000
        query_limited_information = 0x1000
        process_terminate = 0x0001
        wait_object_0 = 0

        handle = kernel32.OpenProcess(
            synchronize | query_limited_information | process_terminate,
            False,
            pid,
        )
        if not handle:
            return not _pid_alive_windows(pid)

        try:
            # Once opened, this handle cannot retarget a successor. Check the
            # selected generation *after* opening it, before terminating it.
            if process is not None and not process.is_running():
                return True
            if verify is not None and not verify():
                return False
            if not kernel32.TerminateProcess(handle, 1):
                return False

            timeout_ms = max(0, int(timeout * 1000))
            wait_result = kernel32.WaitForSingleObject(handle, timeout_ms)
            return wait_result == wait_object_0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        logger.debug("Windows process termination failed for pid=%s", pid, exc_info=True)
        return False


def get_process_command(pid: int) -> str | None:
    """The command line ``pid`` runs, or None when it cannot be read.

    psutil reads it in this process. A ``ps`` or PowerShell child per lookup
    took seconds on Windows, and failed outright where a setuid ``ps`` cannot
    run, as under a macOS sandbox: there a start could not tell the recorded
    UI from another program and replaced it, orphaning the UI still serving.
    Only another user's process, which psutil may not read on macOS, still
    asks ``ps``; on Windows such a process reads as None.
    """

    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        argv = psutil.Process(pid).cmdline()
    except psutil.AccessDenied:
        return None if os.name == "nt" else _get_process_command_from_ps(pid)
    except (psutil.Error, OSError):
        return None
    if not argv:
        return None
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def _get_process_command_from_ps(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:
        return None
    command = (getattr(result, "stdout", "") or "").strip()
    return command or None


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False

    if os.name == "nt":
        return _pid_alive_windows(pid)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, SystemError):
        return False
    try:
        status = psutil.Process(pid).status()
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True
    except psutil.Error:
        return True
    dead_statuses = {psutil.STATUS_ZOMBIE}
    status_dead = getattr(psutil, "STATUS_DEAD", None)
    if status_dead is not None:
        dead_statuses.add(status_dead)
    return status not in dead_statuses


def process_create_time(pid: int) -> float | None:
    """Wall-clock start time of a process, or ``None`` if it can't be read.

    Used to tell a recorded pid apart from an unrelated process that later reused
    the same pid (notably across a reboot): a reused pid has a different start
    time, so ``(pid, create_time)`` identifies the original process.
    """
    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.Error, ValueError, TypeError):
        return None


@lru_cache(maxsize=1)
def _linux_boot_id() -> str | None:
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return boot_id or None


def process_start_token(pid: int) -> str | None:
    """When a process started, as a value no clock adjustment changes; None if it cannot be read.

    This is the one identity of a running process: a recorded ``(pid, token)``
    still names the same execution after the wall clock or the boot time moves,
    or the machine reboots, and never names a process that later reused the
    pid. A token is returned only when every part of it was read; otherwise
    None, which every caller treats as unverifiable.

    - Linux counts a process's start in clock ticks since boot (field 22 of
      ``/proc/<pid>/stat``). psutil turns that into wall-clock time through the
      boot time, which moves whenever the clock is stepped -- by a VM's time
      sync, a WSL2 resume, NTP catching up after boot. The ticks, with the boot
      they count from, do not move. Ticks restart at every boot, so without
      the boot id there is no token.
    - macOS (and NetBSD) store the wall-clock time a process started, but
      psutil's ``create_time()`` adds the change in whole seconds of
      ``kern.boottime`` since psutil was imported, and the system time daemon
      moves ``kern.boottime`` in routine adjustments. The same process then
      reads a second later or earlier, and differently in two processes that
      imported psutil at different times. The stored value is what psutil
      itself uses for process identity (``Process._get_ident``), through
      ``create_time(monotonic=True)``. That accessor is private, so a psutil
      without it reads as None.
    - Windows stores the creation time with the process, and psutil reads it
      back unchanged.
    - Elsewhere (FreeBSD, OpenBSD, ...) the start psutil reads moves with
      system clock updates, as psutil itself warns, and no stable one is
      available: no process there has a token, so a record of one is
      unverifiable.
    """

    if sys.platform.startswith("linux"):
        try:
            ticks = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError, ValueError):
            return None
        boot_id = _linux_boot_id()
        if boot_id is None or not ticks.isdigit():
            return None
        return f"{boot_id}:{ticks}"
    monotonic = sys.platform == "darwin" or sys.platform.startswith("netbsd")
    if not monotonic and sys.platform != "win32":
        return None
    try:
        process = psutil.Process(pid)
        start = process._proc.create_time(monotonic=True) if monotonic else process.create_time()
        return repr(float(start))
    except (psutil.Error, AttributeError, TypeError, ValueError, OSError):
        return None


def process_start_seconds(pid: int) -> float | None:
    """When a process started, as the platform's own tools print it; None if it cannot be read.

    This is a wall-clock time, so it is never an identity on its own: it is what
    ``ps -o lstart`` shows, which records written before start tokens carry.
    Linux computes it from the boot time and the start ticks, as procps does, and
    macOS keeps the wall-clock time the process started, which psutil reads back
    unadjusted through ``create_time(monotonic=True)``.
    """

    try:
        process = psutil.Process(pid)
        if sys.platform == "darwin" or sys.platform.startswith("netbsd"):
            return float(process._proc.create_time(monotonic=True))
        return float(process.create_time())
    except (psutil.Error, AttributeError, TypeError, ValueError, OSError):
        return None


def process_age_seconds(pid: int) -> float | None:
    """How long a process has run; None if it cannot be read.

    Linux counts it from the boot, in the same ticks the start is recorded in,
    so a step of the wall clock does not change it. Elsewhere it is the wall
    clock's distance from the start.
    """

    if sys.platform.startswith("linux"):
        try:
            ticks = int(Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[19])
            uptime = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
            return max(0.0, uptime - ticks / os.sysconf("SC_CLK_TCK"))
        except (OSError, IndexError, ValueError):
            return None
    try:
        return max(0.0, time.time() - float(psutil.Process(pid).create_time()))
    except (psutil.Error, TypeError, ValueError, OSError):
        return None


def _safe_resolve_path(value: str | Path) -> Path | None:
    try:
        return Path(value).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _path_is_service_entry(path: Path, current_main: Path | None) -> bool:
    resolved = _safe_resolve_path(path)
    if resolved is None:
        return False
    if resolved == current_main:
        return True
    root = resolved.parent
    try:
        if path.name == "service_main.py":
            return root.name == "vibe" and (root / "runtime.py").exists()
        if path.name == "main.py":
            return (root / "vibe" / "runtime.py").exists() and (root / "core" / "controller.py").exists()
    except OSError:
        # The process list can show a script inside another user's private home.
        return False
    return False


def _systemd_scope_target_argv(args: list[str]) -> list[str] | None:
    if not args:
        return None
    executable_name = Path(args[0].strip("\"'")).name.lower()
    if executable_name != "systemd-run":
        return None
    try:
        separator = args.index("--")
    except ValueError:
        return None
    if "--scope" not in args[1:separator]:
        return None
    target = args[separator + 1 :]
    return target or None


def _service_entry_arg_from_argv(args: list[str]) -> str | None:
    if not args:
        return None
    executable_name = Path(args[0].strip("\"'")).name.lower()
    scope_target = _systemd_scope_target_argv(args)
    if scope_target is not None:
        return _service_entry_arg_from_argv(scope_target)
    if executable_name.startswith("python"):
        for arg in args[1:]:
            cleaned_arg = arg.strip("\"'")
            if cleaned_arg in {"-c", "-m"}:
                return None
            if cleaned_arg.startswith("-"):
                continue
            return cleaned_arg
        return None
    if Path(args[0].strip("\"'")).name in {"main.py", "service_main.py"}:
        return args[0].strip("\"'")
    return None


def _service_entry_path(command: str | None, *, include_scope_wrapper: bool = True) -> Path | None:
    if not command:
        return None
    try:
        args = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not include_scope_wrapper and _systemd_scope_target_argv(args) is not None:
        return None
    entry_arg = _service_entry_arg_from_argv(args)
    return Path(entry_arg) if entry_arg else None


def _command_looks_like_service_entry(command: str | None, *, cwd: str | None = None) -> bool:
    path = _service_entry_path(command)
    return path is not None and _matches_service_entry(path, cwd)


def _matches_service_entry(path: Path, cwd: str | None) -> bool:
    current_main = _safe_resolve_path(get_service_main_path())
    if not path.is_absolute():
        # Never substitute the inspector's working directory for an unreadable one.
        if not cwd or not Path(cwd).is_absolute() or (cwd_path := _safe_resolve_path(cwd)) is None:
            return False
        path = cwd_path / path
    return _path_is_service_entry(path, current_main)


def _process_is_service_session_leader(pid: int) -> bool:
    if os.name == "nt":
        return True
    try:
        return os.getsid(pid) == pid
    except OSError:
        return False


def _process_command_from_info(proc) -> str | None:
    """Name a scanned process from what psutil already collected, or not at all.

    This is asked for every process on the machine, so it has to be cheap. It
    used to fall back to `get_process_command`, which on Windows then launched
    `powershell -Command Get-CimInstance ...` -- and a second `pwsh` when the
    first says nothing -- once per process. A per-process external shell inside
    a whole-machine walk is invisible on Linux, where that fallback is a /proc
    read, and on Windows it is a `vibe stop` that prints nothing and never
    returns. That is how gh-v3.1.1rc10 died.

    Nothing is lost by stopping here. The scan looks for lock-less Avibe
    daemons; those are processes this install started, whose command line
    psutil can read. One it cannot read is by construction not ours, and the
    authoritative owner comes from the service lock rather than from this scan.
    """

    info = getattr(proc, "info", {}) or {}
    cmdline = info.get("cmdline")
    if cmdline:
        return shlex.join(str(part) for part in cmdline if str(part))
    return None


def _process_cwd(proc) -> str | None:
    try:
        return proc.cwd()
    except (psutil.Error, OSError, AttributeError):
        return None


class _AmbiguousEnvError(ValueError):
    """Raised when a case-insensitive Windows environment has conflicting duplicates."""


def _process_env_lookup(
    env: Mapping[str, str],
    key: str,
    *,
    case_insensitive: bool,
) -> tuple[bool, str | None]:
    if not case_insensitive:
        if key not in env:
            return False, None
        return True, env.get(key)
    target = key.casefold()
    found = False
    matched_value: str | None = None
    for name, value in env.items():
        if name.casefold() != target:
            continue
        if not found:
            found = True
            matched_value = value
        elif value != matched_value:
            raise _AmbiguousEnvError(key)
    return found, matched_value


def _process_env_value(env: Mapping[str, str], key: str, *, case_insensitive: bool) -> str | None:
    found, value = _process_env_lookup(env, key, case_insensitive=case_insensitive)
    return value if (found and value) else None


def _is_windows_env() -> bool:
    return os.name == "nt"


def _is_unambiguous_absolute_path(raw: str, *, is_windows: bool) -> bool:
    """Return True iff *raw* is an unambiguous absolute path on the target OS.

    On Windows this requires a drive letter or UNC share root AND an absolute
    rooted path (rejecting drive-less rooted paths such as ``\\Users\\alice``
    and drive-relative paths such as ``C:Users\\alice`` so the verifier never
    silently inherits its own current drive or CWD).
    """
    if not raw:
        return False
    if is_windows:
        import ntpath

        drive, _ = ntpath.splitdrive(raw)
        return bool(drive) and ntpath.isabs(raw)
    import posixpath

    return posixpath.isabs(raw)


def _process_user_home_dir(env: Mapping[str, str], *, is_windows: bool | None = None) -> str | None:
    """Resolve the target process's unambiguous absolute home directory.

    Matches Python's ``Path.home()`` / ``os.path.expanduser('~')``:
    - POSIX: ``HOME`` only.
    - Windows: ``USERPROFILE`` if present in *env* (never falling through when
      present but empty/invalid), else ``HOMEDRIVE`` + ``HOMEPATH`` (never
      ``HOME`` on Windows, matching ``ntpath.expanduser``). Drive-less rooted
      ``HOMEPATH`` returns ``None`` rather than inheriting the verifier's drive.
    """
    windows = _is_windows_env() if is_windows is None else is_windows
    if not windows:
        value = _process_env_value(env, "HOME", case_insensitive=False)
        if not value or not _is_unambiguous_absolute_path(value, is_windows=False):
            return None
        return value

    import ntpath

    found_up, userprofile = _process_env_lookup(env, "USERPROFILE", case_insensitive=True)
    if found_up:
        if not userprofile or not _is_unambiguous_absolute_path(userprofile, is_windows=True):
            return None
        return userprofile

    found_hp, homepath = _process_env_lookup(env, "HOMEPATH", case_insensitive=True)
    if not found_hp or not homepath:
        return None
    found_hd, homedrive = _process_env_lookup(env, "HOMEDRIVE", case_insensitive=True)
    drive_prefix = homedrive if (found_hd and homedrive) else ""
    combined = ntpath.join(drive_prefix, homepath)
    if not _is_unambiguous_absolute_path(combined, is_windows=True):
        return None
    return combined


def _expand_process_explicit_home(raw: str, env: Mapping[str, str], *, is_windows: bool) -> str | None:
    """Expand explicit ``AVIBE_HOME`` using *env*'s own home (never verifier's)."""
    if raw == "~" or raw.startswith("~/") or (is_windows and raw.startswith("~\\")):
        user_home = _process_user_home_dir(env, is_windows=is_windows)
        if not user_home:
            return None
        if is_windows:
            import ntpath

            suffix = raw[1:].lstrip("/\\")
            if suffix and ntpath.splitdrive(suffix)[0]:
                return None
            expanded = ntpath.join(user_home, suffix) if suffix else user_home
        else:
            import posixpath

            suffix = raw[1:].lstrip("/")
            expanded = posixpath.join(user_home, suffix) if suffix else user_home
        return expanded if _is_unambiguous_absolute_path(expanded, is_windows=is_windows) else None
    if raw.startswith("~"):
        return None
    if not _is_unambiguous_absolute_path(raw, is_windows=is_windows):
        return None
    return raw


def _paths_equal_for_os(left: Path, right: Path, *, is_windows: bool) -> bool | None:
    if is_windows:
        import ntpath

        return ntpath.normcase(ntpath.normpath(str(left))) == ntpath.normcase(ntpath.normpath(str(right)))
    if left == right:
        return True
    # Let the volume decide case and filesystem aliases, not a blanket case fold.
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _process_home_matches_current(
    proc,
    *,
    require_marker: bool = True,
    is_windows: bool | None = None,
) -> bool | None:
    current_home = _safe_resolve_path(paths.get_vibe_remote_dir())
    if current_home is None:
        return None
    try:
        env = proc.environ()
    except (psutil.Error, OSError, AttributeError):
        return None
    windows = _is_windows_env() if is_windows is None else is_windows
    try:
        explicit_home = _process_env_value(env, paths.AVIBE_HOME_ENV, case_insensitive=windows)
        if explicit_home:
            if windows and os.name != "nt":
                return None
            expanded = _expand_process_explicit_home(explicit_home, env, is_windows=windows)
            if expanded is None:
                return None
            resolved = _safe_resolve_path(expanded)
            if resolved is None:
                return None
            return _paths_equal_for_os(resolved, current_home, is_windows=windows)
        has_avibe_marker = (
            str(_process_env_value(env, SHUTDOWN_INTENT_ENV, case_insensitive=windows) or "").lower()
            in {"1", "true", "yes"}
        )
        has_avibe_marker = has_avibe_marker or (
            str(_process_env_value(env, "VIBE_DISABLE_STDOUT_LOGGING", case_insensitive=windows) or "").lower()
            in {"1", "true", "yes"}
        )
        if require_marker and not has_avibe_marker:
            return None
        home = _process_user_home_dir(env, is_windows=windows)
        if not home:
            return None
        if windows and os.name != "nt":
            return None
        # Match config.paths.get_vibe_remote_dir() precedence exactly: when both
        # `.avibe` and `.vibe_remote` exist as distinct entries, `.avibe` wins.
        home_path = Path(home)
        avibe_dir = home_path / paths.AVIBE_HOME_DIRNAME
        legacy_dir = home_path / paths.LEGACY_HOME_DIRNAME
        try:
            if avibe_dir.exists() or avibe_dir.is_symlink():
                effective_home = avibe_dir
            elif legacy_dir.exists() or legacy_dir.is_symlink():
                effective_home = legacy_dir
            else:
                effective_home = avibe_dir
        except OSError:
            return None
        resolved = _safe_resolve_path(effective_home)
        if resolved is None:
            return None
        return _paths_equal_for_os(resolved, current_home, is_windows=windows)
    except _AmbiguousEnvError:
        return None


def service_processes(*, include_unverified: bool = False) -> list[dict]:
    """Return Avibe service processes associated with the current data dir.

    The service lock remains the authoritative owner signal. This process scan is
    deliberately secondary: it detects extra lock-less daemons left behind by
    older lifecycle bugs, but only treats a process as actionable when its
    command looks like Avibe's service entry point and its environment maps to
    the current AVIBE_HOME. Do not require session leadership here: legacy and
    container launchers may background ``python main.py`` from a shell without
    creating a new session, and those lock-less services still need recovery.
    """
    processes: list[dict] = []
    try:
        iterator = psutil.process_iter(attrs=["pid", "cmdline"])
    except psutil.Error:
        return processes
    for proc in iterator:
        info = getattr(proc, "info", {}) or {}
        pid = info.get("pid")
        if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
            continue
        # Both stop and start walk the whole table. Reject impossible commands
        # from the collected fields before probing the OS or resolving files.
        command = _process_command_from_info(proc)
        path = _service_entry_path(command, include_scope_wrapper=False)
        if path is None:
            continue
        try:
            alive = pid_alive(pid)
        except Exception as exc:
            logger.warning("Failed to inspect possible service process pid=%s: %s", pid, exc)
            continue
        if not alive:
            continue
        session_leader = _process_is_service_session_leader(pid)
        if not _matches_service_entry(path, None if path.is_absolute() else _process_cwd(proc)):
            continue
        lock_owner = service_lock_held_by(pid)
        home_match = _process_home_matches_current(proc)
        if not (lock_owner or home_match is True or (include_unverified and home_match is None)):
            continue
        processes.append(
            {
                "pid": pid,
                "command": command,
                "lock_owner": lock_owner,
                "home_match": home_match,
                "session_leader": session_leader,
            }
        )
    return processes


def extra_service_process_pids(owner_pid: int | None = None, *, include_unverified: bool = False) -> list[int]:
    pids: list[int] = []
    for process in service_processes(include_unverified=include_unverified):
        pid = process.get("pid")
        if not isinstance(pid, int) or pid == owner_pid:
            continue
        if include_unverified or process.get("home_match") is True or process.get("lock_owner") is True:
            pids.append(pid)
    return sorted(set(pids))


def service_process_running() -> bool:
    return resolve_service_owner_pid(include_starting=False) is not None or bool(extra_service_process_pids())


def verified_service_running() -> bool:
    """Report whether a service holding the service lock is running.

    ``service_process_running`` answers a different question -- whether anything at
    all occupies this data dir -- and ``start_service`` is right to ask that one,
    because a half-started child must still block a second start. Deciding whether
    the instance has a working service needs the narrower fact: a process that
    reserved the pid and never acquired the lock is not a service, it is a failed
    start, and a restart record describing that failure must not be demoted to
    history because the wreckage is still running.

    That argument does not stop at the lock, and this function used to. A process
    that acquired the lock and never finished starting is not a working service
    either -- it is the same failed start one step further along, since the lock is
    taken BEFORE the database is migrated and the controller built. So the holder
    must also have published ``SERVICE_PHASE_RUNNING``. Without that, a release
    that hangs in its migration holds the lock forever and reads as healthy, which
    is precisely the state the upgrade rollback exists to end.

    A dead holder cannot keep the lock, since the kernel drops it when the process
    goes, so liveness needs no separate check beyond that.

    This is the one owner of "does this instance have a working service".
    ``service_instance_lock_available`` owns the different question ``start_service``
    asks -- whether anything at all would block a second start -- and callers must
    not mix them: a holder mid-startup blocks a start AND is not yet running, and
    both answers are correct for their own question.

    Cheap by construction: one open, one non-blocking lock attempt, and one small
    read, and unlike the broader probe it never scans the process table.
    """

    lock_available, holder_pid = service_instance_lock_available()
    if lock_available:
        return False
    return holder_pid is not None and service_instance_started(holder_pid)


def _pid_reservation_is_fresh(pid_path: Path, pid: int, *, max_age: float = SERVICE_SLOW_START_TIMEOUT_SECONDS) -> bool:
    try:
        pidfile_mtime = pid_path.stat().st_mtime
    except OSError:
        return False
    create_time = process_create_time(pid)
    latest_signal = max(pidfile_mtime, create_time or 0)
    return time.time() - latest_signal <= max_age


_STOP_PID_POLL_INTERVAL_SECONDS = 0.025


def stop_pid(
    pid: int, timeout: float = 5, *, shutdown_reason: str = "stop_pid", process: psutil.Process | None = None,
    pidfd: int | None = None, on_signaled: Callable[[], None] | None = None,
) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not pid_alive(pid):
        return False

    if os.name == "nt":
        if process is not None:
            return _terminate_process_windows(pid, timeout=timeout, process=process)
        return _terminate_process_windows(pid, timeout=timeout)

    # psutil's send_signal checks the Process object's original birth time
    # before each signal, including escalation after the grace period.
    def send_signal(sig):
        if pidfd is not None:
            signal.pidfd_send_signal(pidfd, sig)
        elif process is not None:
            process.send_signal(sig)
        else:
            os.kill(pid, sig)

    write_shutdown_intent(pid, signum=signal.SIGTERM, reason=shutdown_reason)
    try:
        logger.info(
            "Sending managed SIGTERM to pid=%s command=%s",
            pid,
            get_process_command(pid),
        )
        send_signal(signal.SIGTERM)
    except psutil.NoSuchProcess:
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, psutil.AccessDenied):
        return False
    deadline = time.monotonic() + timeout
    if on_signaled is not None:
        on_signaled()
    while True:
        if not pid_alive(pid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_STOP_PID_POLL_INTERVAL_SECONDS, remaining))
    try:
        logger.warning("Sending managed SIGKILL to pid=%s command=%s", pid, get_process_command(pid))
        send_signal(signal.SIGKILL)
    except (ProcessLookupError, psutil.NoSuchProcess):
        return True
    except (OSError, psutil.AccessDenied):
        return False
    deadline = time.monotonic() + timeout
    while True:
        if not pid_alive(pid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_STOP_PID_POLL_INTERVAL_SECONDS, remaining))
    logger.error("Managed SIGKILL did not terminate pid=%s command=%s", pid, get_process_command(pid))
    return False


def _log_path(name: str) -> Path:
    return paths.get_runtime_dir() / name


def _windows_venv_base(python: Path) -> Path:
    """Read the selected redirector's base without running another interpreter."""
    config = python.parent.parent / 'pyvenv.cfg'
    try:
        lines = config.read_text(encoding='utf-8-sig').splitlines()
    except UnicodeError as exc:
        raise OSError('Cannot read the selected virtual environment configuration') from exc
    homes = [value.strip() for line in lines for key, sep, value in [line.partition('=')]
             if sep and key.strip().casefold() == 'home']
    if len(homes) != 1 or not Path(homes[0]).is_absolute() or '\x00' in homes[0]:
        raise OSError('Cannot locate the selected virtual environment’s base Python')
    return Path(homes[0]) / python.name


def _owned_python_options(argv, env):
    """Keep the selected virtualenv, but give Popen a handle to its worker, not its redirector."""
    if sys.platform != 'win32' or not argv:
        return {'env': env}
    python = Path(argv[0])
    if not python.is_absolute() or python.name.lower() not in ('python.exe', 'pythonw.exe'):
        return {'env': env}
    if not (python.parent.parent / 'pyvenv.cfg').is_file():
        return {'env': env}
    current = os.path.normcase(str(python)) == os.path.normcase(sys.executable)
    base = getattr(sys, '_base_executable', None) if current else _windows_venv_base(python)
    if not base or not Path(base).is_absolute() or not Path(base).is_file():
        raise OSError('Cannot locate the selected virtual environment’s base Python')
    if python.samefile(base):
        if not current or sys.prefix == sys.base_prefix:
            return {'env': env}
        # A directly launched service can report the redirector as its own base.
        # Bypass it again so the worker sees the service as parent. Only this
        # running generation already has a launcher to fall back to.
        try:
            base = _windows_venv_base(python)
            if not base.is_file() or python.samefile(base):
                raise OSError('No distinct base Python')
        except OSError:
            logger.warning('Cannot locate the Python behind %s; keeping the venv launcher', python)
            return {'env': env}
    # As in multiprocessing on Windows: lpApplicationName is the base image,
    # argv[0] identifies the requested generation and CPython opens that venv.
    return {'executable': str(base), 'env': {**(os.environ if env is None else env), '__PYVENV_LAUNCHER__': str(python)}}


_POSIX_TEMP_ROOT = Path("/tmp")


def _usable_temp_dir(path: Path) -> bool:
    if not path.is_absolute():
        return False
    try:
        info = path.lstat()
        return (
            stat.S_ISDIR(info.st_mode)
            and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            and os.access(path, os.W_OK | os.X_OK)
        )
    except (OSError, ValueError):
        return False


def _resident_temp_root(env: dict[str, str]) -> Path | None:
    # tempfile.gettempdir() caches the launcher's choice, not the OS default.
    if sys.platform == "darwin":
        from core.avault_verification import _darwin_user_temp_dir

        root = _darwin_user_temp_dir()
    elif sys.platform == "win32":
        local = next((v for k, v in env.items() if k.upper() == "LOCALAPPDATA"), None)
        if not local or Path(local).drive.startswith("\\\\") or local.startswith("//"):
            return None
        root = Path(local) / "Temp"
    else:
        root = _POSIX_TEMP_ROOT
        if getattr(os, "ST_NOEXEC", 0) and os.statvfs(root).f_flag & os.ST_NOEXEC:
            return None
    if root is None or not _usable_temp_dir(root):
        return None
    if sys.platform == "win32":
        # os.access does not check the directory ACL on Windows.
        with tempfile.TemporaryFile(dir=root):
            pass
    return root


def _reset_resident_temp(child_env: dict[str, str]) -> None:
    """Keep working owner overrides, not scratch paths tied to the launching job."""
    from core.caller_context import CALLER_CONTEXT_ENV_NAMES
    from core.watch_protocol import WATCH_CYCLE_ENV_NAMES

    windows = sys.platform == "win32"
    names = [key for key in child_env if (key.upper() if windows else key) in ("TMPDIR", "TMP", "TEMP")]
    if not names:
        return
    try:
        root = _resident_temp_root(child_env)
    except (AttributeError, OSError, ValueError):
        root = None
    if root is None:
        logger.warning("No usable system temp directory; keeping the launcher's temp environment")
        return

    # Check provenance before independent_process_env strips the same markers.
    markers = CALLER_CONTEXT_ENV_NAMES | WATCH_CYCLE_ENV_NAMES | {"RUNNER_TEMP"}
    ephemeral = not markers.isdisjoint(child_env)
    roots = {Path(os.path.realpath(root))}
    if sys.platform == "darwin":
        roots.add(Path(os.path.realpath(_POSIX_TEMP_ROOT)))
    for name in names:
        path = Path(child_env[name])
        if ephemeral or not _usable_temp_dir(path) or roots.intersection(Path(os.path.realpath(path)).parents):
            child_env[name] = str(root)


def _spawn_runtime_log_sink(path: Path) -> subprocess.Popen:
    env = os.environ.copy()
    _reset_resident_temp(env)
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "vibe.log_sink",
            str(path),
            "--max-bytes",
            str(RUNTIME_LOG_MAX_BYTES),
            "--retain-bytes",
            str(RUNTIME_LOG_RETAIN_BYTES),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(get_working_dir()),
        close_fds=True,
        **_owned_python_options([sys.executable], env),
        **isolated_subprocess_kwargs(console=False),
    )


def _spawn_runtime_log_sinks(stdout_path: Path, stderr_path: Path) -> tuple[subprocess.Popen, subprocess.Popen]:
    stdout_sink = _spawn_runtime_log_sink(stdout_path)
    try:
        stderr_sink = _spawn_runtime_log_sink(stderr_path)
    except Exception:
        if stdout_sink.stdin is not None:
            stdout_sink.stdin.close()
        raise
    if stdout_sink.stdin is None or stderr_sink.stdin is None:
        if stdout_sink.stdin is not None:
            stdout_sink.stdin.close()
        if stderr_sink.stdin is not None:
            stderr_sink.stdin.close()
        raise RuntimeError("Failed to create runtime log sink pipes")
    return stdout_sink, stderr_sink


def independent_process_env(
    env: dict[str, str] | None,
 ) -> dict[str, str]:
    """Build the environment for a process Avibe owns, not one it runs for a caller.

    The service, the UI server, the connector and the restart supervisor all
    outlive the call that started them and act as the installation. The caller
    provenance the current process may be carrying belongs to that call, so it
    stops here — the child's own entry point is Owner work and would refuse it
    anyway. ``None`` is materialized rather than passed through to ``Popen``,
    because an implicit inherit would carry the caller across too.

    A Watch waiter's own cycle stops here for the same reason. A restart issued
    from inside a waiter otherwise leaves the service holding that Watch's id,
    and every Agent shell started from it takes itself for that managed Watch.
    """

    from core.caller_context import environment_without_caller_context
    from core.watch_protocol import WATCH_CYCLE_ENV_NAMES

    child_env = dict(os.environ if env is None else env)
    _reset_resident_temp(child_env)
    # A service launched from an Agent shell is not a descendant for worker cleanup.
    for name in (*WATCH_CYCLE_ENV_NAMES, PROCESS_IDENTITY_ENV, PROCESS_HOME_ENV):
        child_env.pop(name, None)
    return environment_without_caller_context(child_env)


#: How long a child that was killed because its spawn failed is waited for.
#: SIGKILL and TerminateProcess are not refusable, so this only bounds a kernel
#: that is slow to deliver them.
SPAWN_DISCARD_REAP_TIMEOUT_SECONDS = 5.0


def discard_spawned_child(process: subprocess.Popen) -> None:
    """Kill and reap a child whose handover to its caller failed.

    Called from inside an ``except`` that re-raises, so it must not replace the
    failure it is cleaning up after: anything it cannot do is logged instead.
    """

    try:
        process.kill()
    except OSError:
        logger.error("Failed to kill pid=%s after its spawn failed", process.pid, exc_info=True)
        return
    try:
        process.wait(timeout=SPAWN_DISCARD_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.error(
            "Killed pid=%s after its spawn failed, but it had not exited after %.0fs",
            process.pid,
            SPAWN_DISCARD_REAP_TIMEOUT_SECONDS,
        )


def _spawn_owned_process(
    args,
    stdout_name: str,
    stderr_name: str,
    env: dict[str, str] | None,
    *,
    hand_over: Callable[[subprocess.Popen], None] | None = None,
    withdraw: Callable[[int], None] | None = None,
    pass_fds: tuple[int, ...] = (),
    bind_process_home: bool = False,
) -> subprocess.Popen:
    """Start a process the caller owns, or leave no process at all.

    A caller can only undo what it knows about. Every step between ``Popen``
    and the moment the caller knows -- closing the parent's copies of the
    child's handles, the pid record that lets any other process find it, the
    caller's own note that it created the child -- used to be able to raise
    with the child already running, and then no caller could see it:
    `cmd_start`'s rollback looked for a UI it had created and found none, and
    the orphan kept the listener every later start then failed to bind. So a
    failure anywhere in that span kills and reaps the child before it
    propagates, and every caller inherits the rule instead of each rolling back
    a window it cannot observe.

    ``hand_over`` is the caller's side of that span: it records the child and
    captures it as created, and it runs inside the guarded region so that
    nothing is handed back half-owned. Once it returns, the caller's own
    rollback can find the child. If the child is discarded instead,
    ``withdraw`` removes whatever part of that record already exists -- but
    only once the child is known to be gone, so a child that could not be
    reaped stays findable.
    """

    stdout_path = _log_path(stdout_name)
    stderr_path = _log_path(stderr_name)
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stdout_sink, stderr_sink = _spawn_runtime_log_sinks(stdout_path, stderr_path)
    # The child holds its own copies of these once it starts; the parent's must
    # still close, or a log sink never sees end-of-file.
    parent_handles = [stdout_sink.stdin, stderr_sink.stdin]
    process: subprocess.Popen | None = None
    try:
        stdin = open(os.devnull, "rb")
        parent_handles.append(stdin)
        child_env = independent_process_env(env)
        if bind_process_home:
            stamp_process_home(child_env)
        process = subprocess.Popen(
            args,
            stdin=stdin,
            stdout=stdout_sink.stdin,
            stderr=stderr_sink.stdin,
            cwd=str(get_working_dir()),
            close_fds=True,
            **({"pass_fds": pass_fds} if pass_fds else {}),
            **_owned_python_options(args, child_env),
            **isolated_subprocess_kwargs(console=False),
        )
        # Closing can fail too, so it happens inside this region and before the
        # handover: once the caller owns the child, nothing here can raise.
        _close_parent_handles(parent_handles)
        if hand_over is not None:
            hand_over(process)
    except BaseException:
        if process is not None:
            discard_spawned_child(process)
            if withdraw is not None and process.returncode is not None:
                _withdraw_quietly(withdraw, process.pid)
        _close_parent_handles(parent_handles, quietly=True)
        raise
    return process


def _withdraw_quietly(withdraw: Callable[[int], None], pid: int) -> None:
    """Remove a discarded child's record without replacing the failure being raised."""

    try:
        withdraw(pid)
    except Exception:
        logger.error("Failed to remove the record of discarded pid=%s", pid, exc_info=True)


def _close_parent_handles(handles: list, *, quietly: bool = False) -> None:
    """Close every handle, then raise the first failure unless ``quietly``.

    Closing an already closed file is a no-op, so the failure path may call this
    again after a close that raised part way through the list.
    """

    first_failure: Exception | None = None
    for handle in handles:
        try:
            handle.close()
        except Exception as exc:
            if quietly:
                logger.debug("Failed to close a spawn handle after the spawn failed", exc_info=True)
            elif first_failure is None:
                first_failure = exc
    if first_failure is not None:
        raise first_failure


def spawn_background(
    args,
    pid_path,
    stdout_name: str,
    stderr_name: str,
    env: dict[str, str] | None = None,
    *,
    start_info: ProcessStartInfo | None = None,
    bind_process_home: bool = False,
):
    """Start a process recorded in ``pid_path``; the record exists iff the child does.

    With ``start_info`` the child is also captured as created before this
    returns, inside the same guarded region: a caller that rolls back what
    ``start_info`` names cannot miss a child this started.
    """

    def hand_over(process: subprocess.Popen) -> None:
        # A reader never sees a half-written record: a full stop acts on it.
        if Path(pid_path) == paths.get_runtime_ui_pid_path():
            _write_runtime_pid(Path(pid_path), process.pid)
        else:
            write_atomic(Path(pid_path), str(process.pid))
        if start_info is not None:
            start_info.capture(process.pid, reused=False)

    # UI reload and ordinary launches share this primitive. Publish the child
    # under the same gate its entry point uses; never wait for readiness here,
    # since the child must take that gate before it can touch runtime state.
    gate = ui_start_exclusion() if Path(pid_path) == paths.get_runtime_ui_pid_path() else nullcontext()
    with gate:
        return _spawn_owned_process(
            args,
            stdout_name,
            stderr_name,
            env,
            hand_over=hand_over,
            bind_process_home=bind_process_home,
            withdraw=lambda pid: _forget_pid_record(pid_path, pid),
        ).pid


def spawn_service_background_process(
    args,
    stdout_name: str,
    stderr_name: str,
    env: dict[str, str] | None = None,
    *,
    hand_over: Callable[[subprocess.Popen], None] | None = None,
    withdraw: Callable[[int], None] | None = None,
) -> subprocess.Popen:
    return _spawn_owned_process(
        args,
        stdout_name,
        stderr_name,
        env,
        hand_over=hand_over,
        withdraw=withdraw,
    )


def spawn_service_background(args, stdout_name: str, stderr_name: str, env: dict[str, str] | None = None) -> int:
    return spawn_service_background_process(args, stdout_name, stderr_name, env=env).pid


def _record_service_pid_reservation(pid: int) -> None:
    _write_runtime_pid(paths.get_runtime_pid_path(), pid)


def _reap_service_start_process(pid: int) -> None:
    process = _SERVICE_START_PROCESSES.pop(pid, None)
    wait = getattr(process, "wait", None)
    if not callable(wait):
        return

    def _wait() -> None:
        try:
            wait()
        except Exception:
            logger.debug("Failed to reap service launcher pid=%s", pid, exc_info=True)

    threading.Thread(
        target=_wait,
        name=f"vibe-service-launcher-reaper-{pid}",
        daemon=True,
    ).start()


def _clear_service_pid_reservation(pid: int) -> None:
    _reap_service_start_process(pid)
    _forget_pid_record(paths.get_runtime_pid_path(), pid)


def _forget_pid_record(pid_path: Path, pid: int) -> None:
    """Remove ``pid_path`` only while it still names ``pid``."""

    if _read_pid_file(pid_path) == pid:
        pid_path.unlink(missing_ok=True)


def _pid_stamp(stat: os.stat_result) -> list[int]:
    return [stat.st_ino, stat.st_mtime_ns]


def _pid_record_lock(path: Path, *, timeout_seconds: float | None = 30.0):
    from storage.lock import MigrationFileLock

    return MigrationFileLock(path.with_suffix(".pid.lock"), timeout_seconds=timeout_seconds)


def _write_runtime_pid(path: Path, pid: int) -> None:
    # Keep the released decimal PID file. Prepare its successor under the
    # writer lock, then publish the identity *before* the numeric-file rename.
    # The companion covers both sides of that rename if the writer dies.
    token = process_start_token(pid)
    with _pid_record_lock(path):
        previous = _RuntimePidRecord._read_locked(path)
        staged = path.with_suffix(".pid.next")
        write_atomic(staged, str(pid))
        try:
            identities = [{"pid": pid, "stamp": _pid_stamp(staged.stat()), "start_token": token}]
            if previous and previous.start_token is not None:
                identities.append({"pid": previous.pid, "stamp": previous.stamp, "start_token": previous.start_token})
            write_json(path.with_suffix(".pid.json"), identities)
            replace_snapshot(staged, path)
        finally:
            staged.unlink(missing_ok=True)


@dataclass
class _RuntimePidRecord:
    pid: int
    path: Path
    stamp: list[int]
    start_token: str | None

    @classmethod
    def read(cls, path: Path, *, timeout_seconds: float | None = 30.0, require_readable: bool = False) -> "_RuntimePidRecord | None":
        # No record is a valid snapshot; avoid creating a directory just to
        # establish absence. Otherwise take the same gate as both writers.
        if require_readable:
            try:
                path.stat()
            except FileNotFoundError:
                return None
        elif not path.exists():
            return None
        with _pid_record_lock(path, timeout_seconds=timeout_seconds):
            return cls._read_locked(path, require_readable=require_readable)

    @classmethod
    def _read_locked(cls, path: Path, *, require_readable: bool = False) -> "_RuntimePidRecord | None":
        try:
            with open_snapshot(path) as stream:
                pid = int(stream.read().decode("utf-8").strip())
                stamp = _pid_stamp(os.fstat(stream.fileno()))
            if pid <= 0:
                raise ValueError('Invalid process number')
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            if require_readable:
                raise
            return None
        try:
            identities = json.loads(read_snapshot(path.with_suffix(".pid.json"), encoding="utf-8"))
        except FileNotFoundError:
            identities = []  # Released numeric-only record.
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot verify process identity for {path}") from exc
        if not isinstance(identities, list) or not all(isinstance(item, dict) for item in identities):
            raise RuntimeError(f"Invalid process identity for {path}")
        return cls._from_identities(pid, path, stamp, identities)

    @classmethod
    def _from_identities(cls, pid, path, stamp, identities):
        for identity in identities:
            if identity.get("pid") == pid and identity.get("stamp") == stamp:
                return cls(pid, path, stamp, identity["start_token"])
        return cls(pid, path, stamp, None)

    def forget(self) -> None:
        with _pid_record_lock(self.path):
            try:
                if _pid_stamp(self.path.stat()) == self.stamp:
                    self.path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass


def recorded_ui_matches(pid: int, *, timeout_seconds: float = 0.5) -> bool:
    """Whether ``pid`` is the UI process currently recorded for this home (``recorded_pid_matches``)."""
    return recorded_pid_matches(paths.get_runtime_ui_pid_path(), pid, timeout_seconds=timeout_seconds)


def recorded_pid_matches(path: Path, pid: int, *, timeout_seconds: float = 0.5, require_readable: bool = False) -> bool:
    """Whether ``pid`` is the process recorded at ``path``, of the service or the UI, by its start token.

    The kernel-resolved peer PID must equal the recorded PID and the live process
    must carry the recorded start token. A released numeric-only record, a numeric
    file rewritten without its identity, a malformed identity or an unreadable
    token never matches; neither argv nor ancestry is consulted. The record lock is
    bounded: a busy lock raises ``TimeoutError`` (temporarily unavailable), never a
    match. With require_readable, an error reading the record or a live start
    token raises OSError; an old record without a token remains a non-match.
    This reads same-user files, so it protects against ordinary local
    callers, not against a process that rewrites this user's runtime records.
    """

    if type(pid) is not int or pid <= 0:
        return False
    from storage.lock import MigrationLockTimeout

    try:
        record = _RuntimePidRecord.read(path, timeout_seconds=timeout_seconds, require_readable=require_readable)
    except MigrationLockTimeout:
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        if require_readable:
            raise OSError('Cannot check process record') from exc
        return False
    if record is None or record.pid != pid or not isinstance(record.start_token, str):
        return False
    token = process_start_token(pid)
    if token is None and require_readable:
        raise OSError('Cannot check live process start')
    return token == record.start_token


def recorded_pid_reused(path: Path, pid: int, *, timeout_seconds: float = 0.05) -> bool:
    """Whether another program has this number by now: both starts are known, and they differ. What cannot be compared is not."""
    from storage.lock import MigrationLockTimeout

    try:
        record = _RuntimePidRecord.read(path, timeout_seconds=timeout_seconds)
    except (MigrationLockTimeout, OSError, RuntimeError, ValueError, KeyError, TypeError):
        return False
    if record is None or record.pid != pid or not isinstance(record.start_token, str):
        return False
    token = process_start_token(pid)
    return token is not None and token != record.start_token


def _verified_service_stop_lock(pid: int) -> bool:
    # A failed probe is not contention, and a stale PID in a contended file
    # is not a lease for a later execution. Older records can use the env proof.
    path = get_service_lock_path()
    try:
        with path.open("r+", encoding="utf-8") as lock:
            st = os.fstat(lock.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or _take_lock_file(lock):
                return False
            owner = json.loads(lock.read(65537))
            return (
                isinstance(owner, dict) and owner.get("pid") == pid
                and isinstance(owner.get("start_token"), str) and owner["start_token"] == process_start_token(pid)
                and os.path.samestat(st, path.lstat()) and not path.parent.is_symlink()
            )
    except (OSError, ValueError):
        return False


def _runtime_stop_target(
    pid: int, role: str, record: _RuntimePidRecord | None,
) -> psutil.Process | None:
    """Only Linux legacy services need the separate atomic pidfd and flock proof."""
    if sys.platform == "linux" and role in {"service", "service-owner"} and (
        (role == "service-owner" and record is None)
        or (record and record.start_token is None and record.path == paths.get_runtime_pid_path())
    ):
        return None  # Neither the lock's contents nor a legacy pidfile are signal authority.
    process = psutil.Process(pid)
    if record and record.start_token is not None:
        token = process_start_token(pid)
        if token is None:
            raise psutil.AccessDenied(pid)
        matches = token == record.start_token
    else:
        argv = process.cmdline()
        if not argv:
            raise psutil.AccessDenied(pid)
        if role == "ui":
            matches = (
                Path(argv[0]).stem.lower().startswith("python") and len(argv) >= 3 and argv[1] == "-c"
                and (
                    _is_ui_server_argv(argv)
                    or argv[2].lstrip().startswith("from vibe.ui_server import run_ui_server\n")
                )
            )
        else:
            cwd = process.cwd()
            if len(argv) == 3 and Path(argv[0]).stem.lower().startswith("python") and argv[1] == "-m":
                matches = argv[2] == "vibe.service_main" or (
                    argv[2] == "main" and _path_is_service_entry(Path(cwd) / "main.py", None)
                )
            else:
                command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
                matches = _command_looks_like_service_entry(command, cwd=cwd)
    if not matches or not process.is_running():
        raise psutil.NoSuchProcess(pid)
    # A birth token identifies an execution, not its data directory. Recheck
    # the selected process, not the earlier scan or the pidfile's location.
    # UIs don't inherit the service-only markers on default-home launches.
    home = _process_home_matches_current(process, require_marker=role != "ui")
    # A conflicting environment cannot establish that a selected owner is gone.
    if home is False and record is not None and role != "service-owner":
        raise psutil.NoSuchProcess(pid)  # The recorded execution isn't this home's. Forget only its stamped record.
    if home is not True and not (
        home is None and role in {"service-owner", "service"} and _verified_service_stop_lock(pid)
    ):
        logger.warning("Refusing %s stop pid=%s: home_unproved (cannot verify this AVIBE_HOME)", role, pid)
        raise psutil.AccessDenied(pid)
    return process


def _linux_service_role(pid: int) -> bool:
    process = psutil.Process(pid)
    argv = process.cmdline()
    if not argv or not re.fullmatch(r"python(?:3(?:\.\d+)?t?)?", Path(argv[0]).name):
        return False
    # Ignore only interpreter switches with no operand and no ability to pick
    # another entry. Everything after the script belongs to that script.
    args = argv[1:]
    while args and re.fullmatch(r"-[BEIu]+", args[0]):
        args = args[1:]
    if args == ["-m", "vibe.service_main"]:
        return True
    if args == ["-m", "main"]:
        entry = Path("main.py")
    elif args and not args[0].startswith("-"):
        entry = Path(args[0])
    else:
        return False
    if not entry.is_absolute():
        cwd = Path(process.cwd())  # The released Docker entry is python main.py.
        if not cwd.is_absolute():
            return False
        entry = cwd / entry
    return _path_is_service_entry(entry, None)


def _service_stop_namespace_agrees() -> bool:
    if os.name == "nt" or sys.platform != "linux":
        return True
    # Multiple NSpid entries (even equal numbers) mean this procfs was mounted
    # by an ancestor PID namespace. Its numbers are not safe signal targets.
    try:
        with Path("/proc/self/status").open("rb") as status:
            ns = [b"NSpid:", str(os.getpid()).encode()]
            if any(line.split() == ns for line in status):
                return True
        reason = "namespace_mismatch"
    except OSError:
        reason = "namespace_unavailable"
    logger.warning("Refusing Linux service stop: %s", reason)
    return False


def _linux_has_lock_descriptor(pid: int, lock_stat: os.stat_result) -> bool | None:
    # Permission denial is normal in restricted containers. Only a readable
    # inventory can contradict an otherwise verified holder.
    try:
        with os.scandir(f"/proc/{pid}/fd") as entries:
            for entry in entries:
                try:
                    if os.path.samestat(entry.stat(), lock_stat):
                        return True
                except FileNotFoundError:
                    continue  # An unrelated descriptor closed during the walk.
    except PermissionError:
        return None
    return False


def _stop_linux_legacy_service(
    pid: int, record: _RuntimePidRecord | None, timeout: float, shutdown_reason: str, runtime_ids: frozenset[str],
    *, refuse_desktop_managed: bool, on_signaled: Callable[[], None] | None = None,
) -> bool:
    """A numeric-only service selection must prove role, home and generation before signalling."""
    def refuse(reason: str) -> bool:
        logger.warning("Refusing Linux service stop pid=%s: %s", pid, reason)
        return False

    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return refuse("pidfd_unavailable")
    reason = "pidfd_unavailable"
    try:
        with ExitStack() as handles:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                return True  # Absence from the verified PID namespace is authoritative.
            handles.callback(os.close, fd)
            reason = "generation_unavailable"
            token = process_start_token(pid)
            if not token:
                return refuse(reason)
            reason = "role_unproved"
            if not _linux_service_role(pid):
                return refuse(reason)

            # Open below the trusted home without following either a redirected
            # runtime directory or a redirected lock. Inspect the opened inode.
            reason = "unsafe_lock_path"
            lock_path = get_service_lock_path()
            directory = os.open(lock_path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            handles.callback(os.close, directory)
            raw = os.open(lock_path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            lock = handles.enter_context(os.fdopen(raw, "r", encoding="utf-8"))
            st = os.fstat(raw)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return refuse(reason)
            if _take_lock_file(lock):
                # A legacy, lockless service can prove its own home. Never
                # downgrade a contested lock's kernel proof to this fallback.
                if record is None or _process_home_matches_current(psutil.Process(pid)) is not True:
                    return refuse("home_unproved")
                _unlock_file(lock)
            else:
                reason = "generation_mismatch"
                # Bound the read of the holder's small JSON record.
                if st.st_size > 65536:
                    return refuse(reason)
                owner = json.loads(lock.read(65537))
                if not isinstance(owner, dict) or owner.get("pid") != pid or owner.get("start_token") != token:
                    return refuse(reason)
                inode = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
                held = ["FLOCK", "ADVISORY", "WRITE", str(pid), inode, "0", "EOF"]
                reason = "listing_unavailable"
                with Path("/proc/locks").open(encoding="ascii") as locks:
                    if not any(line.split()[1:] == held for line in locks):
                        return refuse("holder_mismatch")
                reason = "descriptor_mismatch"
                if _linux_has_lock_descriptor(pid, st) is False:
                    return refuse(reason)
            reason = "unsafe_lock_path"
            current = lock_path.lstat()
            if (current.st_nlink != 1 or not os.path.samestat(st, current)
                    or not os.path.samestat(os.fstat(directory), lock_path.parent.lstat())):
                return refuse(reason)
            reason = "record_changed"
            if record and (record.pid != pid or _pid_stamp(record.path.stat()) != record.stamp):
                return refuse(reason)
            if process_start_token(pid) != token:
                return refuse("generation_mismatch")
            refuse_foreign_desktop_process(pid, "service", runtime_ids)
            if refuse_desktop_managed:
                refuse_desktop_managed_process(pid, "service", require_managed_flag=bool(runtime_ids))
            reason = "signal_unavailable"
            return stop_pid(
                pid, timeout=timeout, pidfd=fd, shutdown_reason=shutdown_reason,
                **({"on_signaled": on_signaled} if on_signaled else {}),
            ) or refuse(reason)
    except (OSError, ValueError, psutil.Error):
        return refuse(reason)


def _stop_runtime_pid(
    pid: int, role: str, record: _RuntimePidRecord | None, *, timeout: float = 5,
    shutdown_reason: str = "stop_pid", runtime_ids: frozenset[str] = frozenset(),
    refuse_desktop_managed: bool = False, on_signaled: Callable[[], None] | None = None,
) -> bool:
    try:
        target = _runtime_stop_target(pid, role, record)
        if target is None:
            stopped = _stop_linux_legacy_service(
                pid, record, timeout, shutdown_reason, runtime_ids, refuse_desktop_managed=refuse_desktop_managed,
                on_signaled=on_signaled,
            )
        else:
            part = "service" if role in {"service-owner", "service-extra"} else role
            refuse_foreign_desktop_process(pid, part, runtime_ids)
            if refuse_desktop_managed:
                refuse_desktop_managed_process(pid, part, require_managed_flag=bool(runtime_ids))
            stopped = stop_pid(
                pid, timeout=timeout, process=target, shutdown_reason=shutdown_reason,
                **({"on_signaled": on_signaled} if on_signaled else {}),
            )
    except psutil.NoSuchProcess:
        stopped = True  # The intended execution is already gone.
    except (psutil.Error, OSError):
        stopped = False  # Unverifiable is not stale: keep the record for retry.
    if not stopped and os.name == "nt" and role in {"service-owner", "service-extra"}:
        # After restart both the venv launcher and its child can be selected.
        # Stopping one can end the other during home verification or before
        # stop_pid's liveness check. Observe exit only; never retry a signal.
        try:
            psutil.Process(pid).wait(timeout=min(timeout, 0.5))
            stopped = True
        except psutil.NoSuchProcess:
            stopped = True
        except (psutil.Error, OSError):
            return False  # Still alive or unverifiable: keep the record.
    if stopped and record:
        record.forget()
    return stopped


def _read_positive_pid(pid_path: Path) -> int:
    pid = int(read_snapshot(pid_path, encoding="utf-8").strip())
    if pid <= 0:
        raise ValueError("Invalid pid")
    return pid


def _read_pid_file(pid_path: Path) -> int | None:
    try:
        return _read_positive_pid(pid_path)
    except (OSError, ValueError):
        return None


def service_lock_held_by(pid: int) -> bool:
    lock_path = get_service_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+", encoding="utf-8")
    try:
        if _try_lock_file(lock_file):
            _unlock_file(lock_file)
            return False
        return _lock_file_pid(lock_file) == pid
    finally:
        lock_file.close()


def _service_start_exit_code(pid: int) -> int | None:
    process = _SERVICE_START_PROCESSES.get(pid)
    if process is None:
        return None
    exit_code = process.poll()
    if exit_code is None:
        return None
    _clear_service_pid_reservation(pid)
    return exit_code


def service_pid_recorded(pid: int) -> bool:
    pid_path = paths.get_runtime_pid_path()
    if not pid_path.exists():
        return False
    try:
        recorded_pid = int(read_snapshot(pid_path, encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return recorded_pid == pid and pid_alive(pid) and service_lock_held_by(pid)


def service_pid_file_points_to_running_service(pid_path: Path | None = None) -> bool:
    pid = _read_pid_file(pid_path or paths.get_runtime_pid_path())
    return bool(pid and service_pid_recorded(pid))


def _pid_alive_for_owner_resolution(pid: int) -> bool:
    try:
        return pid_alive(pid)
    except Exception as exc:
        logger.warning("Failed to inspect service owner pid=%s: %s", pid, exc)
        return False


def _pid_home_matches_current(pid: int, *, require_marker: bool = True) -> bool | None:
    try:
        return _process_home_matches_current(psutil.Process(pid), require_marker=require_marker)
    except (psutil.Error, OSError):
        return None


def _service_reservation_home(pid: int | None) -> bool | None:
    """False rules out a reservation. Unknown blocks admission but never authorizes a signal."""
    if not pid or not _pid_alive_for_owner_resolution(pid) or _pid_mismatches_service(pid):
        return False
    return _pid_home_matches_current(pid)


def resolve_service_owner_pid(*, include_starting: bool = True) -> int | None:
    """Resolve the live service owner for this data dir.

    The flock in ``service.lock`` is the authoritative owner signal. The pidfile
    is still useful for fast reuse and for a just-spawned service that has not
    acquired the lock yet, but it must not be the only lifecycle source of truth.
    """
    pid_path = paths.get_runtime_pid_path()
    recorded_pid = _read_pid_file(pid_path)
    if recorded_pid and _pid_alive_for_owner_resolution(recorded_pid):
        if service_pid_recorded(recorded_pid):
            return recorded_pid

    available, lock_holder_pid = service_instance_lock_available()
    if not available and lock_holder_pid and _pid_alive_for_owner_resolution(lock_holder_pid):
        return lock_holder_pid
    if include_starting and available and _service_reservation_home(recorded_pid) is True:
        return recorded_pid
    return None


def service_occupant_pid() -> int | None:
    """A possible occupant blocks stop success and listener startup, but is not an owner."""
    owner = resolve_service_owner_pid(include_starting=False)
    if owner is not None:
        return owner
    pid = _read_pid_file(paths.get_runtime_pid_path())
    return pid if _service_reservation_home(pid) is not False else None


def recorded_home_unverified(path: Path) -> int | None:
    """Explain a refused stop without reporting an unverified PID as this home's service."""
    pid = _read_pid_file(path)
    if (
        pid
        and _pid_alive_for_owner_resolution(pid)
        and _pid_home_matches_current(
            pid,
            require_marker=path != paths.get_runtime_ui_pid_path(),
        )
        is None
    ):
        return pid
    return None


def wait_for_service_pid(pid: int, timeout: float = SERVICE_LOCK_READY_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if service_pid_recorded(pid):
            _reap_service_start_process(pid)
            return True
        if _service_start_exit_code(pid) is not None:
            return False
        if not pid_alive(pid):
            _clear_service_pid_reservation(pid)
            return False
        time.sleep(0.1)
    ready = service_pid_recorded(pid)
    if ready:
        _reap_service_start_process(pid)
    elif _service_start_exit_code(pid) is not None:
        return False
    return ready


def stop_process(
    pid_path,
    timeout=5,
    *,
    runtime_ids: frozenset[str] = frozenset(),
    part: str = "process",
    refuse_desktop_managed: bool = False,
):
    record = _RuntimePidRecord.read(pid_path)
    if record is None:
        return False
    role = part if part != "process" else ("ui" if pid_path == paths.get_runtime_ui_pid_path() else "service")
    if role == "service" and not _service_stop_namespace_agrees():
        return False
    return _stop_runtime_pid(
        record.pid,
        role,
        record,
        timeout=timeout,
        runtime_ids=runtime_ids,
        refuse_desktop_managed=refuse_desktop_managed,
    )


def write_status(state, detail=None, service_pid=None, ui_pid=None):
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # Preserve started_at across consecutive "running" writes so the UI can
    # show a stable service start time. Reset it on transitions in/out of
    # running state, AND when the service PID has changed (e.g. a forced
    # restart that goes running -> running but with a new process).
    started_at = None
    if state == "running":
        previous = read_json(paths.get_runtime_status_path()) or {}
        if (
            previous.get("state") == "running"
            and previous.get("started_at")
            and previous.get("service_pid") == service_pid
        ):
            started_at = previous["started_at"]
        else:
            started_at = now_iso
    payload = {
        "state": state,
        "detail": detail,
        "service_pid": service_pid,
        "ui_pid": ui_pid,
        "updated_at": now_iso,
    }
    if started_at:
        payload["started_at"] = started_at
    write_json(paths.get_runtime_status_path(), payload)


def read_status():
    return read_json(paths.get_runtime_status_path()) or {}


def _pid_mismatches_service(pid: int) -> bool:
    command = get_process_command(pid)
    if not command:
        logger.warning(
            "Reusing existing service pid=%s because its command line could not be inspected",
            pid,
        )
        return False
    try:
        cwd = psutil.Process(pid).cwd()
    except (psutil.Error, OSError):
        cwd = None
    return not _command_looks_like_service_entry(command, cwd=cwd)


class ServiceState(NamedTuple):
    """What this data dir's service is doing right now."""

    state: str
    detail: str
    service_pid: int | None
    owner_pid: int | None
    extra_pids: list[int]

    @property
    def running(self) -> bool:
        return self.state in {"running", "degraded"}


def resolve_service_state(*, detect_extra_processes: bool = True) -> ServiceState:
    """The one answer to what state word describes this instance's service.

    Everything that reports or records that word asks here, because the word is
    the same fact each time and every place that derived it independently got the
    same case wrong: the lock is taken BEFORE the database is migrated and the
    controller is built, so its holder occupies this instance long before it can
    serve anything. Reading that occupancy as `running` is how a release that
    hung in its migration read as healthy for eight days with nobody served.

    `starting` is therefore a state of its own rather than a shade of running:
    something is here, it holds the lock, and it is not serving. `degraded` stays
    what it was -- a service process holding no lock, which is a different fault
    with a different repair.

    Only a record that positively says so produces `starting`, never the absence
    of one saying otherwise. This function reports; it does not adjudicate. A
    machine that lost its lock record has a service on it either way, and telling
    its owner it is starting -- forever, since nothing will ever write the record
    it is waiting for -- trades a stuck instance that reads healthy for a healthy
    instance that reads stuck.
    """

    owner_pid = resolve_service_owner_pid(include_starting=False)
    extra_pids: list[int] = []
    if detect_extra_processes:
        extra_pids = extra_service_process_pids(owner_pid=owner_pid)
    if owner_pid:
        detail = f"pid={owner_pid}"
        if extra_pids:
            detail = f"{detail}; extra_service_pids={','.join(str(pid) for pid in extra_pids)}"
        if service_instance_still_starting(owner_pid):
            if service_instance_migrating(owner_pid):
                return ServiceState(
                    "starting", DATABASE_MIGRATING_DETAIL,
                    owner_pid, owner_pid, extra_pids,
                )
            return ServiceState("starting", f"{detail} has not finished starting", owner_pid, owner_pid, extra_pids)
        return ServiceState("running", detail, owner_pid, owner_pid, extra_pids)
    if extra_pids:
        return ServiceState(
            "degraded",
            f"lockless service process detected pid={extra_pids[0]}",
            extra_pids[0],
            None,
            extra_pids,
        )
    return ServiceState("stopped", "process not running", None, None, [])


def _starting_record_outlived_its_start(status: dict) -> bool:
    """Whether a persisted `starting` has outlived the start it describes.

    `starting` survives a resolved `stopped` on purpose: between the spawn and
    the moment the child takes the instance lock there is a window where nothing
    resolves as running, and reporting that window as `stopped` would make every
    healthy start look like a failure. But unlike `setup` and `error`, `starting`
    is a claim about a process that is expected to arrive, so it holds only for
    as long as that arrival is still possible. Before any live lock holder has
    arrived, the ordinary SERVICE_SLOW_START_TIMEOUT_SECONDS budget applies.
    A live migrating holder is resolved separately and never reaches this
    stopped-state fallback. Past that deadline a persisted `starting` record
    describes a process that died on the way, not a machine coming up.
    """

    updated_at = status.get("updated_at")
    if not isinstance(updated_at, str):
        return True
    try:
        written_at = calendar.timegm(time.strptime(updated_at, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        # Every status write stamps `updated_at`, so a record without a readable
        # one cannot be dated at all. Treat it as expired rather than as fresh:
        # an undatable `starting` that is believed lasts forever, and the whole
        # point of the deadline is that this state must not be permanent.
        return True
    return time.time() - written_at > SERVICE_SLOW_START_TIMEOUT_SECONDS


def render_status(*, detect_extra_processes: bool = True, language: str = "en"):
    status = read_status()
    resolved = resolve_service_state(detect_extra_processes=detect_extra_processes)
    owner_pid = resolved.owner_pid
    extra_pids = resolved.extra_pids
    running = resolved.running
    # A resolved `stopped` does not overwrite a persisted `setup`, `starting` or
    # `error`: those describe a machine with nothing running on purpose, and this
    # function reports what is running, not what was meant to. `starting` is the
    # exception with a deadline -- see above -- because it is the only one of the
    # three that describes something in flight.
    overwritable = {"running", "degraded"}
    if status.get("state") == "starting" and _starting_record_outlived_its_start(status):
        overwritable.add("starting")
    if resolved.state != "stopped" or status.get("state") in overwritable:
        status["state"] = resolved.state
        status["detail"] = resolved.detail
        status["service_pid"] = resolved.service_pid
    failure = service_start_failure(language=language) if not running else None
    if failure is not None:
        # The last start ended for a reason the service recorded; nothing has
        # started since (a start that did clears the record).
        status["state"] = "error"
        status["detail"] = failure["detail"]
        status["code"] = failure["code"]
        if "startup_refusal" in failure:
            status["startup_refusal"] = failure["startup_refusal"]
    elif owner_pid and resolved.state == 'starting' and resolved.detail == DATABASE_MIGRATING_DETAIL:
        status['code'] = 'database_migrating'
        status.update(database_progress(owner_pid))
    else:
        status.pop("code", None)
    if extra_pids:
        status["extra_service_pids"] = extra_pids
    else:
        status.pop("extra_service_pids", None)
    status["service_owner_pid"] = owner_pid
    status["running"] = running
    status["pid"] = owner_pid or (extra_pids[0] if extra_pids else None)
    # A supervisor may bring the service up from an older install than the
    # last activation; it is not refused, so say so here.
    from vibe.upgrade import generation_downgrade, process_generation

    downgrade = generation_downgrade(process_generation(owner_pid)) if owner_pid else None
    if downgrade is not None:
        status["generation_downgrade"] = downgrade.as_dict()
    else:
        status.pop("generation_downgrade", None)
    restart_status = read_json(get_restart_status_path())
    if restart_status:
        status["restart"] = restart_status
    internal_server_status = read_json(paths.get_internal_server_status_path())
    if internal_server_status:
        # The internal server cannot outlive its service: it runs on that
        # process's loop and owns a socket that dies with it. A SIGKILL leaves
        # no shutdown path to correct the file, so a live "ready" without a
        # service owner is stale by definition rather than something to report.
        if not running and str(internal_server_status.get("state") or "") not in {"stopped", "error"}:
            internal_server_status = {**internal_server_status, "state": "stopped", "stale": True}
        status["internal_server"] = internal_server_status
    try:
        if owner_pid:
            from core.show_git import show_git_checkpointing_active

            checkpointing_available = show_git_checkpointing_active()
        else:
            from core.git_binary import resolve_git

            checkpointing_available = resolve_git() is not None
        if checkpointing_available:
            status.pop("show_git_checkpoints", None)
        else:
            status["show_git_checkpoints"] = "degraded: Git checkpoint service unavailable"
    except Exception:
        status["show_git_checkpoints"] = "degraded: Git checkpoint status failed"
    return json.dumps(status, indent=2)


def _raise_service_start_not_ready(pid: int, *, timeout: float) -> None:
    if pid_alive(pid):
        raise RuntimeError(
            f"Vibe service process pid={pid} did not acquire the service lock within {timeout:.0f} seconds"
        )
    _clear_service_pid_reservation(pid)
    raise RuntimeError(f"Vibe service process pid={pid} did not acquire the service lock")


def _raise_service_started_but_never_ran(pid: int, *, timeout: float) -> None:
    """The service was identified and never reported itself up.

    Kept apart from :func:`_raise_service_start_not_ready` because the two are
    different failures that used to be reported as one. That one means nothing
    on this machine ever claimed to be the service. This one is the incident
    behind the rollback work: something did claim it, took the lock, and then
    died or hung inside its own startup -- which is exactly how an upgrade to a
    release that cannot start looks from outside, and saying "did not acquire
    the service lock" about it sends whoever reads the log looking for a lock
    contention that is not there.
    """

    owner_pid = resolve_service_owner_pid() or pid
    if not pid_alive(owner_pid):
        _clear_service_pid_reservation(owner_pid)
        raise RuntimeError(f"Vibe service process pid={owner_pid} exited while starting up")
    if service_instance_migrating(owner_pid):
        raise RuntimeError(
            f"Vibe service process pid={owner_pid} is still migrating after the "
            f"{SERVICE_MIGRATION_TIMEOUT_SECONDS:.0f}-second startup hard cap"
        )
    if service_instance_still_starting(owner_pid):
        raise RuntimeError(
            f"Vibe service process pid={owner_pid} acquired the service lock but did not "
            f"finish starting within {timeout:.0f} seconds"
        )
    _raise_service_start_not_ready(owner_pid, timeout=timeout)


# --- cgroup resource-governance bootstrap -----------------------------------
#
# ``core/resource_governance.py`` can only move agent subprocesses into a
# memory-capped cgroup when Avibe itself runs inside a *delegated* cgroup
# subtree. A normal login lands the service in a root-owned, non-delegated
# ``session-*.scope`` where ``mkdir`` returns EPERM, so governance is inert.
#
# The kernel's delegation-containment rule forbids a non-root process from
# migrating itself out of that session scope into the user manager's delegated
# tree (the common ancestor ``user-<uid>.slice`` is root-owned). The only way
# in is to be *launched* inside the delegated tree. ``systemd-run --user
# --scope`` does exactly that: it asks the user systemd manager to create a
# transient scope under ``user@<uid>.service/app.slice`` (qiqi-owned, memory +
# pids delegated) and then ``execve()``s into the target — so the launched
# process keeps its real pid and cmdline (no supervising parent), and Avibe's
# pid-tracking is unaffected.
#
# This is best-effort and fails open: on macOS, without systemd, without a live
# user manager, when governance is disabled, or when linger can't be confirmed,
# the prefix is empty and the service starts exactly as before.

SYSTEMD_SCOPE_PREFIX = (
    "systemd-run",
    "--user",
    "--scope",
    "-q",  # suppress the "Running scope as unit ..." banner from the log sink
    "-p",
    "Delegate=yes",
    "-p",
    "TasksMax=infinity",
    "--",
)


def _resource_governance_mode() -> str:
    try:
        from config.v2_config import V2Config
        from core.resource_governance import config_from_runtime

        return str(config_from_runtime(V2Config.load()).get("mode") or "auto").strip().lower()
    except Exception:
        # Absent/broken config must not block startup; treat as the default.
        return "auto"


def _current_username() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return str(os.getuid())


def _linger_is_enabled(user: str) -> bool:
    try:
        result = subprocess.run(
            ["loginctl", "show-user", user, "-p", "Linger"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    return "Linger=yes" in (result.stdout or "")


def _ensure_linger_enabled(*, allow_enable: bool) -> bool:
    """Confirm that the user lingers, enabling it only when explicitly allowed.

    Once the service lives under ``user@<uid>.service`` instead of a login
    session scope, logind tears that manager down on last-session-end unless
    lingering is enabled — which would kill Avibe on the first SSH logout.
    ``loginctl enable-linger`` changes persistent account state, so automatic
    governance only observes it. Explicitly enabled governance may opt in to
    that change. Fail open: if we can't confirm linger, skip the scope wrap.
    """
    user = _current_username()
    if _linger_is_enabled(user):
        return True
    if not allow_enable:
        return False
    try:
        subprocess.run(
            ["loginctl", "enable-linger", user],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    return _linger_is_enabled(user)


def _systemd_run_self_test_ok(timeout: float = 5.0) -> bool:
    """Bounded dry-run so DBus/user-manager flakiness surfaces here, not as an
    opaque 'service did not acquire lock' timeout 30s later."""
    try:
        result = subprocess.run(
            [*SYSTEMD_SCOPE_PREFIX, "true"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception:
        return False
    return result.returncode == 0


def systemd_scope_possible() -> bool:
    """Read-only prerequisites shared by stop-window prewarm and launch.

    A possible scope is enough to skip prewarm. Only the actual launch may
    load governance configuration, change linger or run a user-manager probe.
    """
    if not sys.platform.startswith("linux") or shutil.which("systemd-run") is None:
        return False
    getuid = getattr(os, "getuid", None)
    if getuid is None or not Path(f"/run/user/{getuid()}/systemd/private").is_socket():
        return False
    try:
        from core.resource_governance import detect_cgroup_root

        return detect_cgroup_root() is not None
    except Exception:
        return False


def maybe_systemd_scope_prefix() -> list[str]:
    """Return the ``systemd-run --user --scope`` argv prefix to launch the
    service inside a delegated user cgroup, or ``[]`` to start unwrapped.

    All predicates must hold; any failure fails open to today's behavior. There
    is deliberately no "already inside our own scope" guard: nested
    ``systemd-run --scope`` creates a harmless *sibling* scope (not a nested
    child), and such a guard would misfire when a governed agent shells out to
    ``vibe restart`` — landing the restarted service inside the old
    memory-capped, ``oom.group`` agent cgroup.
    """
    if not systemd_scope_possible():
        return []
    governance_mode = _resource_governance_mode()
    if governance_mode == "disabled":
        return []
    if not _ensure_linger_enabled(allow_enable=governance_mode == "enabled"):
        logger.info(
            "cgroup scope bootstrap: could not confirm user linger; "
            "starting service without a delegated user scope"
        )
        return []
    if not _systemd_run_self_test_ok():
        logger.info(
            "cgroup scope bootstrap: systemd-run self-test failed; "
            "starting service without a delegated user scope"
        )
        return []
    return list(SYSTEMD_SCOPE_PREFIX)


def _adopt_scoped_service_owner(prev_pid: int) -> int | None:
    """Adopt the authoritative ``service.lock`` holder if it differs from ``prev_pid``.

    Called on every tick of ``_wait_for_scoped_service_pid``. ``--scope`` exec()s
    into the target, so ``prev_pid`` is normally already the real service pid and
    the owner matches it (no-op). This exists to stay correct on any host where a
    shim survives as a distinct parent: the flock in ``service.lock`` is the
    authoritative owner signal (see ``resolve_service_owner_pid``), so if a
    *different* live process now holds it, adopt that pid instead of the shim's.
    Returns the adopted pid, or ``None`` to leave ``prev_pid`` in place.
    """
    owner = resolve_service_owner_pid(include_starting=False)
    if owner and owner != prev_pid and pid_alive(owner):
        # The shim's Popen must not be attributed to `owner`, but a long-lived
        # caller still needs to wait() it after the service exits.
        _reap_service_start_process(prev_pid)
        _record_service_pid_reservation(owner)
        logger.info(
            "cgroup scope bootstrap: adopting lock-holder pid=%s as the service owner (shim pid=%s)",
            owner,
            prev_pid,
        )
        return owner
    return None


def _wait_for_scoped_service_pid(spawn_pid: int, timeout: float) -> int | None:
    """Poll a ``systemd-run --user --scope`` launch until it is lock-verified.

    ``--scope`` exec()s into the target, so ``spawn_pid`` is normally already the
    service pid. To stay correct even if a shim ever survives as a distinct
    parent, the ``service.lock`` flock holder is authoritative: on every tick we
    adopt a differing live lock holder, so we never settle on an unverified
    (possibly wrapper) pid. Returns the ready pid, or ``None`` if it neither
    became ready nor left a live owner within ``timeout``.
    """
    pid = spawn_pid
    deadline = time.monotonic() + timeout
    while True:
        if service_pid_recorded(pid):
            _reap_service_start_process(pid)
            return pid
        adopted = _adopt_scoped_service_owner(pid)
        if adopted is not None:
            pid = adopted
            continue
        # The spawn process is gone and nobody holds the lock -> startup failed.
        if _service_start_exit_code(spawn_pid) is not None:
            if resolve_service_owner_pid(include_starting=False) is None:
                return None
        elif not pid_alive(pid) and resolve_service_owner_pid(include_starting=False) is None:
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def wait_for_service_ready(
    spawn_pid: int, timeout: float = SERVICE_SLOW_START_TIMEOUT_SECONDS,
    *, on_progress: Callable[[str], None] | None = None,
) -> int | None:
    """Wait until the service has finished starting and return its owner pid.

    Two questions, in order. WHICH process is the service: unlike
    ``wait_for_service_pid()``, which only confirms a *specific* pid, this
    resolves the real ``service.lock`` holder, so a pid handed back by
    ``start_service()`` that was a launcher/wrapper never taking the lock (e.g. a
    surviving ``systemd-run`` parent under some host configuration) is replaced by
    the live owner instead of waited on forever. Then: is that process UP --
    ``SERVICE_PHASE_RUNNING``, which it publishes after migrating the database and
    building its controller.

    The second question is the one a caller acting on the answer needs. The lock
    is taken before the migration runs, so a holder can own the lock and then die
    on it; anything that stopped at the lock reports a healthy start and leaves.
    That is the whole shape of an upgrade taking an instance dark.

    Ordinary startup spends ``timeout``. Time explicitly in database preparation
    pauses that budget, with a separate 30-minute hard cap for the whole wait.
    The phase never counts as readiness; owner death still fails immediately.
    """
    started = time.monotonic()
    deadline = started + timeout
    hard_deadline = started + max(timeout, SERVICE_MIGRATION_TIMEOUT_SECONDS)
    owner_pid = _wait_for_scoped_service_pid(spawn_pid, timeout)
    if owner_pid is None:
        return None
    previous_tick = time.monotonic()
    was_migrating = False
    while True:
        if not pid_alive(owner_pid):
            return None
        if service_instance_started(owner_pid):
            return owner_pid
        now = time.monotonic()
        migrating = service_instance_migrating(owner_pid)
        if was_migrating:
            deadline += now - previous_tick
        if migrating != was_migrating:
            detail = (
                "Database preparation in progress (space check, backup, migration or validation); waiting for service readiness."
                if migrating else "Database preparation phase ended; waiting for service readiness."
            )
            logger.info(detail)
            if on_progress is not None:
                on_progress(detail)
        if now >= hard_deadline or (not migrating and now >= deadline):
            return None
        previous_tick = now
        was_migrating = migrating
        time.sleep(0.05)


def _start_scoped_service_result(
    spawn_pid: int,
    *,
    initial_ready_timeout: float,
    wait_for_ready: bool,
) -> int:
    """Resolve the final service pid for a scoped launch, polling+adopting the
    authoritative lock holder rather than trusting the spawn pid."""
    # A scoped launch must resolve to a lock-verified pid, so give the first
    # phase a floor even when the caller passed initial_ready_timeout=0 (e.g.
    # restart_supervisor): the spawn pid alone is not a trustworthy owner signal
    # under a scope wrapper. In the common exec() case this returns as soon as
    # the service acquires the lock, so the floor rarely costs anything.
    first_timeout = max(initial_ready_timeout, SERVICE_LOCK_READY_TIMEOUT_SECONDS)
    ready = _wait_for_scoped_service_pid(spawn_pid, first_timeout)
    if ready is not None:
        return ready
    exit_code = _service_start_exit_code(spawn_pid)
    if exit_code is not None and resolve_service_owner_pid(include_starting=False) is None:
        raise RuntimeError(
            f"Vibe service process pid={spawn_pid} exited with code {exit_code} before acquiring the service lock"
        )
    if not wait_for_ready:
        candidate = resolve_service_owner_pid() or spawn_pid
        if pid_alive(candidate):
            logger.warning(
                "Scoped Vibe service pid=%s has not acquired the service lock yet; "
                "continuing while it finishes startup",
                candidate,
            )
            return candidate
    ready = _wait_for_scoped_service_pid(spawn_pid, SERVICE_SLOW_START_TIMEOUT_SECONDS)
    if ready is not None:
        return ready
    exit_code = _service_start_exit_code(spawn_pid)
    if exit_code is not None:
        raise RuntimeError(
            f"Vibe service process pid={spawn_pid} exited with code {exit_code} before acquiring the service lock"
        )
    _raise_service_start_not_ready(spawn_pid, timeout=SERVICE_SLOW_START_TIMEOUT_SECONDS)
    return spawn_pid


def service_environment(base: Mapping[str, str]) -> dict[str, str]:
    """Use the same daemon markers on both sides of a restart handoff."""
    env = {**base, "VIBE_DISABLE_STDOUT_LOGGING": "1", SHUTDOWN_INTENT_ENV: "1"}
    mod = sys.modules[__name__]
    env.pop(mod.GO_FD_ENV, None)
    env.pop(mod.ACK_FD_ENV, None)
    env.pop(mod.switch_proof.SECRET_ENV, None)  # Only the Web UI answers with it, and only it removes it.
    return env


def start_service(
    *,
    prewarm: ServicePrewarm | None = None,
    wait_for_ready: bool = True,
    initial_ready_timeout: float = SERVICE_LOCK_READY_TIMEOUT_SECONDS,
    start_info: ProcessStartInfo | None = None,
    launcher: ServiceLauncher | None = None,
) -> int:
    """Start the service and return the pid, by default only once it is up.

    Two questions, and this function exists because they were being answered by
    the same value. WHICH process is the service is settled below, by taking the
    spawn lock, reconciling the pid file against the live lock holder and
    launching if nobody holds it. WHETHER that process is up is settled here,
    once, for every way the answer can be reached.

    The split is the fix. `_resolve_service_pid()` has seven places it can hand a
    pid back -- a recorded pid file, a lock holder whose command does not match,
    a scoped launch adopting its owner, a fresh spawn taking the lock -- and only
    one of them ever waited for the running phase. Every other caller of
    `wait_for_ready=True` got "the lock was taken", which is the state an
    instance is in when the release that took it is about to die on its own
    migration. The Dashboard recorded that as a started service and the doctor
    recorded it as a successful repair, both correctly trusting the parameter.

    Waiting out here also takes the wait off the spawn lock, where a slow start
    used to block every other caller for the length of it.

    Both phases spend one ordinary-startup deadline, not one each. Explicit
    database preparation pauses that budget inside `wait_for_service_ready`,
    subject to its migration hard cap. Otherwise SERVICE_SLOW_START_TIMEOUT_SECONDS
    is the budget for a service starting, and taking the lock and reaching the
    serving state are two phases of that single event -- so passing the constant
    to each in turn let a start that is slow in both cost a caller twice the
    number the configuration states, on the Dashboard and doctor paths where
    someone is waiting for the answer. Measuring from here also makes the bound
    mean what it says whichever of `_resolve_service_pid`'s several returns
    produced the pid, including the ones that did no waiting at all.
    """

    deadline = time.monotonic() + SERVICE_SLOW_START_TIMEOUT_SECONDS
    pid = _resolve_service_pid(
        prewarm=prewarm,
        wait_for_ready=wait_for_ready,
        initial_ready_timeout=initial_ready_timeout,
        launcher=launcher,
        start_info=start_info,
    )
    if not wait_for_ready:
        return pid
    ready_pid = wait_for_service_ready(pid, timeout=max(0.0, deadline - time.monotonic()))
    if ready_pid is None:
        _raise_service_started_but_never_ran(pid, timeout=SERVICE_SLOW_START_TIMEOUT_SECONDS)
    claim_ready_service(ready_pid, started_pid=pid)
    if start_info is not None:
        start_info.capture(ready_pid, reused=start_info.reused)
    from vibe.install_generations import collect_install_generations

    collect_install_generations()
    return ready_pid


def _resolve_service_pid(
    *,
    prewarm: ServicePrewarm | None = None,
    wait_for_ready: bool,
    initial_ready_timeout: float,
    launcher: ServiceLauncher | None,
    start_info: ProcessStartInfo | None,
) -> int:
    """Which process is the service, starting one if nothing holds the lock.

    Answers only that. Whether the process it names has finished starting is
    `start_service()`'s to establish -- see its docstring for why that is not
    left to the individual returns below.
    """

    from storage.migrations import guard_source_checkout_default_state_bootstrap
    from vibe.desktop_runtime import desktop_runtime_id

    def result(pid: int, *, reused: bool) -> int:
        # A process this call did not start is reused only when it is the
        # caller's own desktop Runtime's; see claim_desktop_runtime_process.
        if reused:
            if prewarm is not None:
                prewarm.abort()
            claim_desktop_runtime_process(pid, "service")
        return start_info.capture(pid, reused=reused) if start_info is not None else pid

    def already_running(*holder_pids: int | None) -> ServiceAlreadyRunningError:
        # A desktop start that finds a service it may not reuse says whose it
        # is not, as a reuse does; one nothing can name is nobody's to claim.
        if desktop_runtime_id() is not None:
            live = [pid for pid in holder_pids if pid and pid_alive(pid)]
            if not live:
                raise DesktopRuntimeClaimRefused("service", "identity_unavailable")
            for pid in live:
                claim_desktop_runtime_process(pid, "service")
        return ServiceAlreadyRunningError(lock_path=get_service_lock_path(), holder_pid=holder_pids[0])

    guard_source_checkout_default_state_bootstrap()
    with _SERVICE_LOCK:
        pid_path = paths.get_runtime_pid_path()
        existing_pid = 0
        if pid_path.exists():
            try:
                existing_pid = int(read_snapshot(pid_path, encoding="utf-8").strip())
            except Exception:
                existing_pid = 0
            # A stale numeric reservation could have been recycled for our
            # parked child. It is not a reusable, already-started service.
            if prewarm is not None and existing_pid == prewarm.pid:
                existing_pid = 0
            if existing_pid and pid_alive(existing_pid):
                if not _pid_mismatches_service(existing_pid):
                    if service_pid_recorded(existing_pid):
                        return result(existing_pid, reused=True)
                    # A copy can have a fresh pid file for a real service in
                    # another home. As in _service_reservation_home, only a
                    # definite mismatch lets us disregard the pending start.
                    if _pid_reservation_is_fresh(pid_path, existing_pid) and _pid_home_matches_current(existing_pid) is not False:
                        return result(existing_pid, reused=True)
                    logger.warning(
                        "Ignoring stale service pid file pid=%s because it never acquired the service lock",
                        existing_pid,
                    )
                lock_available, lock_holder_pid = service_instance_lock_available(settle=True)
                if not lock_available:
                    if lock_holder_pid and pid_alive(lock_holder_pid):
                        if lock_holder_pid == existing_pid:
                            logger.warning(
                                "Reusing service pid=%s from lock even though the pid file command does not "
                                "match this CLI install",
                                existing_pid,
                            )
                            return result(lock_holder_pid, reused=True)
                    raise already_running(lock_holder_pid)
                logger.warning(
                    "Ignoring stale service pid file pid=%s because it does not match the Vibe service",
                    existing_pid,
                )
            pid_path.unlink(missing_ok=True)

        lock_available, lock_holder_pid = service_instance_lock_available(settle=True)
        if not lock_available:
            if lock_holder_pid and lock_holder_pid == existing_pid and pid_alive(lock_holder_pid):
                return result(lock_holder_pid, reused=True)
            raise already_running(lock_holder_pid)

        parked_pid = prewarm.pid if prewarm is not None else None
        extra_pids = [pid for pid in extra_service_process_pids() if pid != parked_pid]
        if extra_pids:
            raise already_running(*extra_pids)

        launcher = launcher or current_service_launcher()
        scope_prefix = maybe_systemd_scope_prefix()
        if scope_prefix:
            logger.info("cgroup scope bootstrap: launching service inside a delegated user scope")
        # The reservation is how anything outside this frame finds a service that
        # has not taken the lock yet -- `stop_service()` included, and so every
        # rollback -- and `start_info` is how the caller knows it created one.
        # Both are written inside the spawn primitive's guarded region, so a
        # failure or a signal before the last of them kills the child instead of
        # leaving one that nothing can stop. Only a findable child is recorded as
        # created: whoever reads `start_info` may rely on the reservation too.
        # Start the window before spawning: a fast child can publish before hand_over.
        since = time.time() if device_channel_release.SHIPS_V1 and start_info is not None else None

        def hand_over(process: subprocess.Popen) -> None:
            if since is not None and start_info is not None:
                start_info.launch = ServiceLaunch(process.pid, process_start_token(process.pid), since)
            _SERVICE_START_PROCESSES[process.pid] = process
            _record_service_pid_reservation(process.pid)
            result(process.pid, reused=False)

        env = service_environment(runtime_environment())
        process = None
        if prewarm is not None:
            if scope_prefix:
                prewarm.abort()  # Scope admission changed while the old service drained.
            else:
                process = prewarm.adopt(independent_process_env(env), hand_over, _clear_service_pid_reservation)
        if process is None:
            process = spawn_service_background_process(
                [*scope_prefix, launcher.python, launcher.main],
                "service_stdout.log",
                "service_stderr.log",
                env=env,
                hand_over=hand_over,
                withdraw=_clear_service_pid_reservation,
            )
        pid = process.pid
        if scope_prefix:
            # Scoped launches resolve their pid via the authoritative lock holder
            # (poll-and-adopt), never by trusting the spawn pid alone.
            resolved_pid = _start_scoped_service_result(
                pid,
                initial_ready_timeout=initial_ready_timeout,
                wait_for_ready=wait_for_ready,
            )
            claim_ready_service(resolved_pid, started_pid=pid)
            return result(resolved_pid, reused=False)
        if initial_ready_timeout > 0 and wait_for_service_pid(pid, timeout=initial_ready_timeout):
            return pid
        exit_code = _service_start_exit_code(pid)
        if exit_code is not None:
            raise RuntimeError(
                f"Vibe service process pid={pid} exited with code {exit_code} before acquiring the service lock"
            )
        if pid_alive(pid) and not wait_for_ready:
            logger.warning(
                "Vibe service process pid=%s has not acquired the service lock after %.1fs; "
                "continuing while it finishes startup",
                pid,
                initial_ready_timeout,
            )
            return pid
        if wait_for_service_pid(pid, timeout=SERVICE_SLOW_START_TIMEOUT_SECONDS):
            return pid
        exit_code = _service_start_exit_code(pid)
        if exit_code is not None:
            raise RuntimeError(
                f"Vibe service process pid={pid} exited with code {exit_code} before acquiring the service lock"
            )
        _raise_service_start_not_ready(pid, timeout=SERVICE_SLOW_START_TIMEOUT_SECONDS)
        return pid


def _ui_health_url(host: str, port: int) -> str:
    from vibe.desktop_runtime import _normalized_bind_host

    health_host = _normalized_bind_host(host)
    if health_host in {"0.0.0.0", ""}:
        health_host = "127.0.0.1"
    elif health_host in {"::", "::0"}:
        health_host = "[::1]"
    elif health_host.startswith("[") and health_host.endswith("]"):
        pass
    elif ":" in health_host:
        health_host = f"[{health_host}]"
    return f"http://{health_host}:{port}/health"


def _ui_health_urls(host: str, port: int) -> tuple[str, ...]:
    from vibe.desktop_runtime import desktop_origin

    primary_url = _ui_health_url(host, port)
    desktop_url = f"{desktop_origin(host, port)}/ready"
    urls = [primary_url]
    if desktop_url not in urls:
        urls.append(desktop_url)
    return tuple(urls)


def _ui_ready_identity_state(response, *, propagate_timeout: bool = False) -> bool | None:
    try:
        payload = json.loads(response.read().decode("utf-8"))
    except TimeoutError:
        if propagate_timeout:
            raise
        return None
    except (AttributeError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None

    return _ui_ready_payload_state(response.status, payload)


def _ui_ready_payload_state(status: int, payload) -> bool | None:
    if not isinstance(payload, dict):
        return None
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        return None
    if payload.get("product") != "avibe" or type(payload.get("ready")) is not bool:
        return None

    controller_runtime_id = payload.get("desktop_runtime_id")
    ui_runtime_id = payload.get("desktop_ui_runtime_id")
    expected_ready = {"schema_version", "product", "ready"}
    if controller_runtime_id is not None and ui_runtime_id is not None:
        return None
    for field, runtime_id in (
        ("desktop_runtime_id", controller_runtime_id),
        ("desktop_ui_runtime_id", ui_runtime_id),
    ):
        if runtime_id is None:
            continue
        if (
            not isinstance(runtime_id, str)
            or len(runtime_id) != 64
            or any(character not in "0123456789abcdef" for character in runtime_id)
        ):
            return None
        expected_ready.add(field)
    if status == 200 and set(payload) == expected_ready and payload["ready"] is True:
        return True

    code = payload.get("code")
    if (
        status == 503
        and isinstance(code, str)
        and bool(code)
        and payload
        == {
            "schema_version": 1,
            "product": "avibe",
            "ready": False,
            "code": code,
        }
    ):
        return None if code == "runtime_identity_invalid" else False
    return None


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    return False


def _ui_server_probe_status(host: str, port: int, timeout: float = 0.5) -> str:
    # The device staging child uses only the synchronous service lock helpers.
    import urllib.request

    for health_url in _ui_health_urls(host, port):
        try:
            with urllib.request.urlopen(health_url, timeout=timeout) as response:
                if health_url.endswith("/ready"):
                    state = _ui_ready_identity_state(response, propagate_timeout=True)
                    if state is True:
                        return "ready"
                    if state is False:
                        return "not_ready"
                    return "incompatible"
                if response.status != 200:
                    return "incompatible"
        except urllib.error.HTTPError as exc:
            if health_url.endswith("/ready"):
                try:
                    state = _ui_ready_identity_state(exc, propagate_timeout=True)
                except TimeoutError:
                    return "timed_out"
                if state is True:
                    return "ready"
                if state is False:
                    return "not_ready"
                return "incompatible"
            return "incompatible"
        except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            return "timed_out" if _is_timeout_error(exc) else "incompatible"
    return "incompatible"


def _ui_server_readiness(host: str, port: int, timeout: float = 0.5) -> bool | None:
    status = _ui_server_probe_status(host, port, timeout=timeout)
    _LAST_UI_PROBE_TIMED_OUT.value = status == "timed_out"
    if status == "ready":
        return True
    if status == "not_ready":
        return False
    return None


def ui_server_healthy(host: str, port: int, timeout: float = 0.5) -> bool:
    return _ui_server_readiness(host, port, timeout=timeout) is True


def ui_server_compatible(
    host: str,
    port: int,
    timeout: float = UI_ADOPTION_PROBE_TIMEOUT_SECONDS,
) -> bool:
    return _ui_server_readiness(host, port, timeout=timeout) is not None


def wait_for_ui_server(host: str, port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ui_server_healthy(host, port):
            return True
        time.sleep(0.1)
    return ui_server_healthy(host, port)


def _wait_for_ui_and_service(ui_pid: int, service_pid: int, host: str, port: int, timeout: float = 30.0) -> bool:
    """Whether the UI answers with the service behind it. Neither is waited for once it has ended."""
    deadline = time.monotonic() + timeout
    while not (healthy := ui_server_healthy(host, port)) and time.monotonic() < deadline:
        if not pid_alive(ui_pid) or not pid_alive(service_pid):
            break
        time.sleep(0.1)
    return healthy


def wait_for_desktop_startup_ready(
    service_pid: int,
    host: str,
    port: int,
    *,
    timeout: float = SERVICE_SLOW_START_TIMEOUT_SECONDS,
) -> int | None:
    """Wait for the UI and Controller together under one startup deadline.

    ``/ready`` is the existing combined UI/Controller readiness contract. The
    service owner lookup is still required to return the authoritative process
    for status and rollback; it never becomes a second readiness predicate.

    Time the service spends updating its database pauses the deadline, under the
    same 30-minute hard cap as ``wait_for_service_ready``. Giving up mid-update
    would roll the start back and kill the update, so every retry would begin the
    copy again and stop at the same point. The phase never counts as readiness.

    It never gives up on a silence of its own: when the deadline passed while
    nobody was asked (a stalled disk, a computer that slept), it asks once more.
    Giving up rolls the start back and ends a service that may be answering.
    """

    # Start the budget before lazy imports so module loading cannot silently
    # extend the caller's --desktop-ready-timeout on a slow machine.
    started = time.monotonic()
    deadline = started + max(0.0, timeout)
    hard_deadline = started + max(max(0.0, timeout), SERVICE_MIGRATION_TIMEOUT_SECONDS)

    import asyncio

    import httpx

    from vibe.desktop_runtime import desktop_origin

    origin = desktop_origin(host, port)

    async def observe(client):
        # The combined exact-origin /ready predicate includes the usable UI,
        # service owner and Controller IPC. LAN /health is not a desktop gate.
        async with client.stream("GET", f"{origin}/ready", headers={"Accept-Encoding": "identity"}) as response:
            length = response.headers.get("content-length")
            if length is not None:
                try:
                    if int(length) > 1024:
                        return False
                except ValueError:
                    return False
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > 1024:
                    return False
                body.extend(chunk)
            try:
                return _ui_ready_payload_state(response.status_code, json.loads(body.decode("utf-8"))) is True
            except (ValueError, UnicodeDecodeError):
                return False

    def migrating() -> bool:
        holder = resolve_service_owner_pid(include_starting=True)
        return holder is not None and service_instance_migrating(holder)

    async def wait(previous_tick: float, was_migrating: bool):
        nonlocal deadline
        current_pid = service_pid
        asked_at = None
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            while True:
                now = time.monotonic()
                # Charge the elapsed interval to the phase observed at its start.
                if was_migrating:
                    deadline = min(hard_deadline, deadline + (now - previous_tick))
                previous_tick = now
                was_migrating = migrating()
                owner_pid = resolve_service_owner_pid(include_starting=False)
                if owner_pid is not None:
                    current_pid = owner_pid
                now = time.monotonic()
                last = now >= deadline
                # Normally a tenth of a second and the look-ups above lie between two questions.
                if last and asked_at is not None and now - asked_at < 1.0:
                    return None
                remaining = DESKTOP_READY_PROBE_TIMEOUT_SECONDS if last else deadline - now
                try:
                    # Bound the entire request including headers and streamed
                    # body, not a fresh socket timeout for each received byte.
                    ready = await asyncio.wait_for(
                        observe(client), min(DESKTOP_READY_PROBE_TIMEOUT_SECONDS, remaining),
                    )
                except (httpx.HTTPError, asyncio.TimeoutError, TimeoutError, OSError):
                    ready = False
                asked_at = time.monotonic()
                if ready:
                    if owner_pid is not None or service_instance_started(current_pid):
                        return current_pid
                if last or not pid_alive(current_pid) and owner_pid is None:
                    return None
                await asyncio.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

    # Client setup can span the end of a database update before the first probe.
    first_tick = time.monotonic()
    return asyncio.run(wait(first_tick, first_tick < deadline and migrating()))


def _macos_origin_owned(holder, owner, target, port):
    """Resolve an incomplete wildcard scan with a direct accept and the kernel socket table."""
    def address(raw):
        ip = ipaddress.ip_address(raw)
        return getattr(ip, 'ipv4_mapped', None) or ip

    def endpoint(pair):
        return address(pair[0]), pair[1]

    def bindings():
        rows = owner.net_connections(kind='tcp')
        if not any(c.status == psutil.CONN_ESTABLISHED and endpoint(c.laddr) == server
                   and endpoint(c.raddr) == peer for c in rows):
            return []
        return [address(c.laddr.ip) for c in rows if c.status == psutil.CONN_LISTEN and c.laddr.port == port]

    path = paths.get_runtime_ui_pid_path()
    record = _RuntimePidRecord.read(path)
    if owner != holder and (not record or record.pid != owner.pid or _runtime_stop_target(record.pid, 'ui', record) != owner):
        return False  # birth token or legacy UI argv + home
    if not all(p.uids().effective == os.geteuid() for p in (owner, holder)):
        return False
    with socket.create_connection((str(target), port), timeout=1) as client:
        server, peer = (target, port), endpoint(client.getsockname())
        if endpoint(client.getpeername()) != server:
            return False
        for _ in range(20):  # connect can precede accept
            if bindings():
                break
            time.sleep(0.025)
        else:
            return False
        # An accept can win a SO_REUSEPORT lottery. Require one matching kernel listener.
        table = subprocess.run(['/usr/sbin/netstat', '-anWl', '-p', 'tcp'], capture_output=True,
                               text=True, check=True, timeout=2)
        title, header, *lines = table.stdout.splitlines()
        if table.stderr or title != 'Active Internet connections (including servers)' or (
                ' '.join(header.split()) != 'Proto Recv-Q Send-Q Local Address Foreign Address (state)'):
            return False
        listeners = []
        for line in lines:
            proto, recv, send, local, foreign, state = line.split()
            if proto not in ('tcp4', 'tcp6', 'tcp46') or not line.isascii() or not recv.isdecimal() or not send.isdecimal():
                return False
            if local == foreign == '*.*' and state == 'CLOSED':
                continue  # unbound TCP socket
            host, number = local.rsplit('.', 1)
            if not number.isdecimal() or not 0 < int(number) <= 65535 or (state == 'LISTEN' and foreign != '*.*'):
                return False
            if state not in ('LISTEN', 'CLOSED', 'SYN_SENT', 'SYN_RCVD', 'ESTABLISHED', 'CLOSE_WAIT',
                             'FIN_WAIT_1', 'FIN_WAIT_2', 'CLOSING', 'LAST_ACK', 'TIME_WAIT'):
                return False
            wildcard = '0.0.0.0' if proto == 'tcp4' else '::'
            ip = address(wildcard if host == '*' else host)
            if state == 'LISTEN' and int(number) == port:
                if ip == target or (ip.is_unspecified and (ip.version == 6 or target.version == 4)):
                    listeners.append(ip)
        return (len(listeners) == 1 and listeners[0] in bindings() and _RuntimePidRecord.read(path) == record
                and service_instance_lock_available() == (False, holder.pid) and service_instance_running(holder.pid)
                and all(p.is_running() and _process_home_matches_current(p, require_marker=False) is True for p in (owner, holder)))


def _is_ui_server_command(command: str) -> bool:
    return "vibe.ui_server" in command and "run_ui_server" in command


def _ui_command_target(argv: list[str] | None, command: str | None) -> tuple[str, str] | None:
    if argv and len(argv) >= 5 and _is_ui_server_argv(argv):
        return argv[3], argv[4]
    if not command:
        return None
    try:
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        tokens = []
    if len(tokens) >= 5 and _is_ui_server_argv(tokens):
        return tokens[3], tokens[4]
    if (
        len(tokens) >= 5
        and "run_ui_server(sys.argv[1], int(sys.argv[2]))" in command
        and tokens[-1].isdigit()
    ):
        return tokens[-2], tokens[-1]
    match = re.search(r"run_ui_server\(\s*['\"]([^'\"]+)['\"]\s*,\s*(\d+)\s*\)", command)
    if match:
        return match.group(1), match.group(2)
    return None


def _should_keep_unresponsive_ui() -> bool:
    from vibe.desktop_runtime import DESKTOP_KEEP_UNRESPONSIVE_UI_ENV

    return os.environ.get(DESKTOP_KEEP_UNRESPONSIVE_UI_ENV) == "1"


def _ui_pid_matches_target(pid: int, host: str, port: int) -> bool:
    from vibe.desktop_runtime import _normalized_bind_host

    argv: list[str] | None = None
    try:
        argv = psutil.Process(pid).cmdline()
    except (psutil.Error, OSError, ValueError):
        argv = None
    target = _ui_command_target(argv, get_process_command(pid))
    if target is None:
        return False
    observed_host, observed_port = target
    return _normalized_bind_host(observed_host) == _normalized_bind_host(host) and observed_port == str(port)


def _pid_matches_ui_server(pid: int) -> bool:
    command = get_process_command(pid)
    if not command:
        return False
    return _is_ui_server_command(command)


def ui_pid_file_points_to_running_ui(pid_path: Path | None = None) -> bool:
    pid = _read_pid_file(pid_path or paths.get_runtime_ui_pid_path())
    return bool(pid and pid_alive(pid) and _pid_matches_ui_server(pid))


def recorded_ui_is_gone(pid_path: Path | None = None, *, require_readable: bool = False) -> bool:
    """Whether no UI runs under the recorded pid, as far as can be known.

    Gone means no record, a dead pid, or a pid now running another program. A
    live pid whose command cannot be read is not gone: it may be the UI, and one
    started beside it would only die on its port. Handover with survivors
    also requires a readable record if one exists.
    """

    try:
        pid = _read_positive_pid(pid_path or paths.get_runtime_ui_pid_path())
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return not require_readable
    try:
        if not pid_alive(pid):
            return True
        command = get_process_command(pid)
    except OverflowError:
        return False
    return command is not None and not _is_ui_server_command(command)


@contextmanager
def ui_start_exclusion(*, timeout_seconds: float | None = None):
    """Serialize UI admission with offline maintenance, not the UI's lifetime."""
    from storage.lock import MigrationFileLock

    with MigrationFileLock(paths.get_runtime_dir() / "ui-start.lock", timeout_seconds=timeout_seconds):
        yield


def _recorded_ui_redirector(pid: int | None) -> bool:
    """A Windows updater can publish the waiting venv launcher instead of its worker."""
    if sys.platform != 'win32' or not pid:
        return False
    try:
        worker = psutil.Process()
        parent = worker.parent()
        if parent is None or parent.pid != pid:
            return False
        # The redirector replaces argv[0] with the base interpreter, forwarding
        # the UI payload and listener arguments unchanged. A running UI that
        # spawned another UI is not a redirector, even with the same arguments.
        argv = parent.cmdline()
        if not _is_ui_server_argv(argv) or argv[1:] != worker.cmdline()[1:]:
            return False
        # Process.exe() can guess argv[0] on denial, which for an ordinary
        # worker is often the venv path too. Require the actual Windows images.
        launcher = Path(parent._proc.exe())
        image = Path(worker._proc.exe())
        return (
            launcher.name.lower() in ('python.exe', 'pythonw.exe')
            and launcher.samefile(sys.executable)
            and not launcher.samefile(image)
            and _windows_venv_base(launcher).samefile(image)
            and recorded_ui_matches(pid)
        )
    except (psutil.Error, OSError, ValueError, AttributeError, TypeError):
        return False


def register_ui_start() -> None:
    """Make direct, container and reload entries visible before accessing state.

    The gate closes the gap between an offline check and a new UI becoming
    visible. It is released before serving: a reload may start its successor
    before the old UI exits, and the service may start alongside the UI.
    """
    with ui_start_exclusion():
        pid_path = paths.get_runtime_ui_pid_path()
        current_pid = os.getpid()
        recorded_pid = _read_pid_file(pid_path)
        # A launcher/reload already published this child under the same gate.
        # A separate direct entry must not steal a live owner's record before
        # it binds: a failed duplicate would otherwise leave that UI unowned.
        if (
            recorded_pid != current_pid
            and not recorded_ui_is_gone(pid_path)
            and not _recorded_ui_redirector(recorded_pid)
        ):
            raise RuntimeError(
                f"Avibe Web UI is already running or starting (pid={recorded_pid}); refusing duplicate startup"
            )
        _write_runtime_pid(pid_path, current_pid)


class OfflineMaintenanceUnavailable(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(
            f"Offline maintenance refused: {reason}. The Avibe service and Web UI must be stopped. "
            "Run 'vibe stop' from a separate terminal, then retry."
        )


def _ui_process_may_be_running() -> bool:
    pid_path = paths.get_runtime_ui_pid_path()
    if pid_path.exists() and _read_pid_file(pid_path) is None:
        return True
    if not recorded_ui_is_gone():
        return True
    # Older/direct entries may have no pidfile, and reload can replace the
    # record while the old UI is still serving. A home-scoped scan covers both.
    # A known UI whose home cannot be read cannot establish safe absence.
    for proc in psutil.process_iter(attrs=["pid", "cmdline"]):
        command = _process_command_from_info(proc)
        if not command or not _is_ui_server_command(command):
            continue
        if _process_home_matches_current(proc, require_marker=False) is not False and pid_alive(proc.pid):
            return True
    return False


@contextmanager
def offline_maintenance():
    """Keep this home offline until the caller's last database handle is closed.

    Lock order: UI admission, then the *raw* service lock, then database work.
    Do not claim service identity or rewrite its pid/lock records. Holding the
    existing service lock also excludes direct main.py launches; the UI gate
    covers entries that do not pass through start_ui(). Neither stops anything.
    """
    from storage.lock import MigrationLockTimeout

    with ExitStack() as held:
        try:
            held.enter_context(ui_start_exclusion(timeout_seconds=0))
            lock_path = get_service_lock_path()
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_file = held.enter_context(lock_path.open("a+", encoding="utf-8"))
            if not _take_service_lock(lock_file):
                raise OfflineMaintenanceUnavailable("the service is running or starting")
            held.callback(_unlock_file, lock_file)
        except MigrationLockTimeout as exc:
            raise OfflineMaintenanceUnavailable("UI startup or another maintenance operation is active") from exc
        except OSError as exc:
            raise OfflineMaintenanceUnavailable("runtime exclusion could not be established") from exc
        try:
            if extra_service_process_pids(include_unverified=True):
                raise OfflineMaintenanceUnavailable("a service process is still live")
            if _ui_process_may_be_running():
                raise OfflineMaintenanceUnavailable("the Web UI is running or its absence cannot be verified")
        except (OSError, psutil.Error) as exc:
            raise OfflineMaintenanceUnavailable("runtime absence could not be verified") from exc
        # Body failures are not admission failures: retention may already have
        # committed batches, so never relabel them as "No retention performed".
        token = _OFFLINE_REGISTRY.set((os.getpid(), paths.get_sqlite_state_path().resolve(), lock_file))
        try:
            yield
        finally:
            _OFFLINE_REGISTRY.reset(token)


def resolve_localhost_family() -> str:
    """Return the loopback family ``localhost`` actually maps to on this host.

    ``"inet"`` when IPv4 loopback resolves (the common dual-stack case),
    ``"inet6"`` only when ``localhost`` is exclusively IPv6. Used by
    ``effective_ui_bind_host`` and ``_origin_host_for_pairing`` so the
    bind family and the cloudflared origin family stay aligned: forcing
    IPv4 unconditionally would regress IPv6-only hosts, while leaving
    resolution to the UI server + cloudflared independently re-creates the
    ::1 vs 127.0.0.1 race that surfaces as 502.
    """
    try:
        infos = socket.getaddrinfo("localhost", None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return "inet"
    families = {info[0] for info in infos}
    if socket.AF_INET in families:
        return "inet"
    if socket.AF_INET6 in families:
        return "inet6"
    return "inet"


def effective_ui_bind_host(config: V2Config, requested_host: str | None = None) -> str:
    """Resolve the host the UI server should bind to.

    When the Avibe Cloud tunnel is enabled, keep loopback-only configs bound
    to loopback. For non-loopback setup hosts, bind to a wildcard so the local
    ``cloudflared`` origin (which dials ``127.0.0.1``/``[::1]``) can reach the
    UI no matter which interface IP the user typed into ``ui.setup_host``
    (Tailscale CGNAT, LAN). The host-trust middleware in ``ui_server`` still
    rejects untrusted peers, so widening the bind does not widen exposure.

    Why: If the user binds to a Tailscale or LAN IP and then enables the
    tunnel, ``cloudflared`` cannot reach the UI on its loopback origin and
    every public request returns 502.

    ``requested_host`` lets callers (e.g. the ``/ui/reload`` endpoint)
    propagate the host from the inbound request without persisting it first;
    when omitted we fall back to ``config.ui.setup_host``.
    """
    setup_host = (requested_host if requested_host is not None else config.ui.setup_host) or "127.0.0.1"
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    if cloud is not None and cloud.enabled:
        normalized = setup_host.strip()
        if normalized.startswith("[") and normalized.endswith("]"):
            normalized = normalized[1:-1]
        # "localhost" is ambiguous on dual-stack hosts and may even be
        # exclusively IPv6. Resolve once and bind to a literal loopback that
        # matches the family _origin_host_for_pairing will hand cloudflared,
        # so the two sides cannot disagree without widening the local socket.
        if normalized.lower() == "localhost":
            return "::1" if resolve_localhost_family() == "inet6" else "127.0.0.1"
        try:
            address = ipaddress.ip_address(normalized)
        except ValueError:
            address = None
        if address is not None and address.is_loopback:
            return address.compressed
        # Pick the wildcard family that matches the user's non-loopback intent
        # so IPv6 setup_host values stay reachable on v6.
        if normalized in {"::", "::0"} or ":" in normalized:
            return "::"
        return "0.0.0.0"
    return setup_host


def ui_server_argv(python: str, host: str, port: int) -> list[str]:
    # Keep the entry-point prefix recognized by both current and older launchers.
    # Only argv crosses the data boundary; the selected interpreter supplies its
    # own installed run_ui_server (including during rollback).
    command = _UI_SERVER_PAYLOAD + " import sys; run_ui_server(sys.argv[1], int(sys.argv[2]))"
    return [python, "-c", command, host, str(port)]


_UI_BIND_RESULT_ENV = "AVIBE_UI_BIND_RESULT_PATH"
_UI_STARTER_ENV = "AVIBE_UI_STARTER_PID"


def _ui_start_remaining(pid: int) -> float:
    """A failed listener probe alone cannot distinguish an unbound child from a stale UI."""
    age = process_age_seconds(pid)
    if age is None or age >= SERVICE_SLOW_START_TIMEOUT_SECONDS:
        return 0.0
    try:
        child = psutil.Process(pid)
        parent = child.parent()
        if parent and child.environ().get(_UI_STARTER_ENV) == str(parent.pid) and pid_alive(parent.pid):
            return SERVICE_SLOW_START_TIMEOUT_SECONDS - age
    except (psutil.Error, OSError):
        pass
    return 0.0


class UIPortInUseError(RuntimeError):
    def __init__(self, port: int):
        super().__init__(f"UI listener port {port} is already in use")
        self.port = port


def _wait_for_ui_bind(pid: int, port: int, result_path: Path) -> None:
    deadline = time.monotonic() + SERVICE_SLOW_START_TIMEOUT_SECONDS
    while True:
        # Observe exit before reading: the child's last action may have been
        # to publish the port error, which takes precedence over a dead PID.
        finished = time.monotonic() >= deadline or not pid_alive(pid)
        try:
            result = result_path.read_text(encoding="ascii")
        except FileNotFoundError:
            result = None
        if result == "in_use":
            raise UIPortInUseError(port)
        if result == "listening":
            return
        if finished:
            raise RuntimeError(f"Avibe Web UI did not confirm startup on port {port}")
        time.sleep(0.05)


def _cleanup_ui_bind_result(directory: tempfile.TemporaryDirectory) -> None:
    # The result can be readable while a Windows handle still prevents deletion.
    # Retry cleanup, not the bind/start, and leave other cleanup errors visible.
    for delay in (0, 0.05, 0.1, 0.2):
        if delay:
            time.sleep(delay)
        try:
            directory.cleanup()
            return
        except PermissionError as exc:
            if sys.platform != "win32" or getattr(exc, "winerror", None) != 32:
                raise
    # This private directory holds only a bind status. A lingering handle
    # must not roll back startup or mask the original bind error.
    logger.warning("Windows still has the UI bind result open; leaving temporary directory %s", directory.name)


def start_ui(
    host,
    port,
    *,
    wait_for_ready: bool = True,
    require_bind: bool = False,
    start_info: ProcessStartInfo | None = None,
    launcher: ServiceLauncher | None = None,
    service_pid: int | None = None,
):
    """``service_pid``: the service was started just before, and the UI is ready only with it. ``start_info`` then says
    whether both answer, for the caller to tell the person."""
    from vibe.desktop_runtime import normalize_desktop_port

    port = normalize_desktop_port(port)
    pid_path = paths.get_runtime_ui_pid_path()
    deadline = time.monotonic() + SERVICE_SLOW_START_TIMEOUT_SECONDS
    while pid_path.exists():
        record = _RuntimePidRecord.read(pid_path)
        existing_pid = record.pid if record else None
        if record and record.start_token is not None and pid_alive(existing_pid):
            live_token = process_start_token(existing_pid)
            if live_token is None:
                logger.warning("Cannot verify recorded UI pid=%s; not starting a replacement", existing_pid)
                return None
            if live_token != record.start_token:
                existing_pid = None
        if existing_pid and pid_alive(existing_pid):
            is_ui_server = _claim_recorded_ui(existing_pid)
            foreign = is_ui_server and _ui_of_another_program(existing_pid)
            _LAST_UI_PROBE_TIMED_OUT.value = False
            if is_ui_server and not foreign and ui_server_compatible(host, port):
                if start_info is not None:
                    start_info.capture(existing_pid, reused=True)
                return existing_pid
            if (
                is_ui_server
                and not foreign
                and _should_keep_unresponsive_ui()
                and getattr(_LAST_UI_PROBE_TIMED_OUT, "value", False)
                and _ui_pid_matches_target(existing_pid, host, port)
            ):
                # Only the desktop shell's first automatic recovery sets
                # AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI=1. While the service/disk
                # is momentarily stalled, keeping the live UI for this exact
                # address avoids killing open pages and spawning a replacement;
                # Retry, terminal starts, and escalated recoveries leave the
                # flag unset so a permanently hung UI is stopped and replaced.
                logger.warning(
                    "Keeping unresponsive live UI process pid=%s for %s:%s instead of replacing it",
                    existing_pid,
                    host,
                    port,
                )
                if start_info is not None:
                    start_info.capture(existing_pid, reused=True)
                return existing_pid
            if is_ui_server:
                # Let the original launcher finish binding. Take no admission lock
                # here: the child needs it. Re-read and reclaim after every wait.
                remaining = _ui_start_remaining(existing_pid) if record.start_token is not None and not foreign else 0.0
                now = time.monotonic()
                deadline = min(deadline, now + remaining)
                if now < deadline:
                    time.sleep(min(0.1, deadline - now))
                    continue
                logger.warning(
                    "Stopping stale UI process pid=%s because required listener or identity checks failed for %s",
                    existing_pid,
                    ", ".join(_ui_health_urls(host, port)),
                )
                if not _stop_runtime_pid(existing_pid, "ui", record):
                    # The stale process still owns the configured listener, so a
                    # replacement would only die on bind while that process kept
                    # serving. Preserve the pid record naming the process that has
                    # to be stopped: unlinking it here would leave the incompatible
                    # UI running with nothing pointing at it.
                    logger.error(
                        "Failed to stop stale UI process pid=%s; preserving pid state and not starting a replacement",
                        existing_pid,
                    )
                    return None
            else:
                logger.warning(
                    "Ignoring stale UI pid file pid=%s because it does not match the Vibe UI server",
                    existing_pid,
                )
        if record:
            record.forget()
        break

    spawn_kwargs = {}
    # `start_info` is captured inside the spawn, not after it returns: in between,
    # a signal left a live UI with a pid record that `cmd_start`'s rollback,
    # which undoes only what `start_info` names as created, never looked at.
    if start_info is not None:
        spawn_kwargs["start_info"] = start_info
    argv = ui_server_argv((launcher or current_service_launcher()).python, host, port)
    env = runtime_environment()
    env[_UI_STARTER_ENV] = str(os.getpid())
    with ExitStack() as launch:
        if require_bind:
            # One private result per launch. HTTP replies only identify the
            # product, not the child we just spawned or the home it serves.
            result_dir = tempfile.TemporaryDirectory(prefix="avibe-ui-bind-")
            launch.callback(_cleanup_ui_bind_result, result_dir)
            result_path = Path(result_dir.name) / "result"
            env[_UI_BIND_RESULT_ENV] = str(result_path)
        pid = spawn_background(argv, pid_path, "ui_stdout.log", "ui_stderr.log", env=env, **spawn_kwargs)
        if require_bind:
            _wait_for_ui_bind(pid, port, result_path)
    if wait_for_ready and service_pid is not None and start_info is not None:
        start_info.answers = _wait_for_ui_and_service(pid, service_pid, host, port)
    elif wait_for_ready and not wait_for_ui_server(host, port):
        logger.warning(
            "Started UI pid=%s but required health checks did not pass for %s",
            pid,
            ", ".join(_ui_health_urls(host, port)),
        )
    return pid


def stop_service(
    *,
    runtime_ids: frozenset[str] = frozenset(),
    shutdown_reason: str = "stop_service",
    refuse_desktop_managed: bool = False,
    on_signaled: Callable[[], None] | None = None,
):
    """Stop every service process; with ``runtime_ids``, only when all are that Runtime's.

    The ids are checked on the very processes this stop selected, before any
    of them is signalled, so a Runtime that took over since an earlier check
    is refused, not stopped.
    """

    with _SERVICE_LOCK:
        if not _service_stop_namespace_agrees():
            return False  # Preflight the whole set, before selection or any signal.
        pid_path = paths.get_runtime_pid_path()
        record = _RuntimePidRecord.read(pid_path)
        owner_pid = resolve_service_owner_pid()
        target_pids: list[int] = []
        if owner_pid is not None:
            target_pids.append(owner_pid)
        target_pids.extend(extra_service_process_pids(owner_pid=owner_pid))
        target_pids = sorted(set(target_pids))
        # Selection grants signal authority only after revalidation. It does
        # not make an unselected, live reservation safe to report as stopped.
        stopped_all = True
        if record and record.pid not in target_pids:
            if _pid_home_matches_current(record.pid) is False:
                record.forget()
                record = None
            elif _pid_alive_for_owner_resolution(record.pid) and not _pid_mismatches_service(record.pid):
                stopped_all = False
        if not target_pids:
            if record:
                try:
                    if _runtime_stop_target(record.pid, "service", record) is None:
                        if not pid_alive(record.pid):
                            record.forget()
                        else:
                            logger.warning("Refusing Linux service stop pid=%s: home_unproved (no selected owner)", record.pid)
                except psutil.NoSuchProcess:
                    record.forget()
                except (psutil.Error, OSError):
                    pass
            return False
        for pid in target_pids:
            refuse_foreign_desktop_process(pid, "service", runtime_ids)
            if refuse_desktop_managed:
                refuse_desktop_managed_process(pid, "service", require_managed_flag=bool(runtime_ids))

        for pid in target_pids:
            stopped = _stop_runtime_pid(
                pid, "service-owner" if pid == owner_pid else "service-extra", record if record and record.pid == pid else None,
                shutdown_reason="stop_pid" if shutdown_reason == "stop_service" else shutdown_reason,
                runtime_ids=runtime_ids,
                refuse_desktop_managed=refuse_desktop_managed,
                # All targets are fixed. Only overlap a single, unambiguous stop.
                on_signaled=on_signaled if len(target_pids) == 1 else None,
            )
            if stopped:
                _reap_service_start_process(pid)
                continue
            stopped_all = False
            logger.error(
                "Failed to stop resolved service process pid=%s; preserving pid and lock state",
                pid,
            )
        return stopped_all


def stop_remote_access_connector() -> bool:
    """Stop this home's tunnel connector; ``False`` when it may still be running.

    Keep the request intact so the next UI restores only requested access.
    """

    try:
        from vibe import remote_access

        result = remote_access.stop_connector()
    except Exception:
        logger.warning("Failed to stop remote access", exc_info=True)
        return False
    if isinstance(result, dict) and result.get("ok") is False:
        logger.warning("Failed to stop remote access: %s", result.get("error"))
        return False
    return True


def stop_ui(
    timings: dict[str, float | bool] | None = None,
    *,
    stop_remote_access: bool = True,
    runtime_ids: frozenset[str] = frozenset(),
    refuse_desktop_managed: bool = False,
):
    """Stop the recorded UI and, by default, the tunnel connector it serves.

    With ``runtime_ids``, a UI that is not that Runtime's is refused, and so is
    its connector: verify ownership before signalling the UI.
    """

    remote_access_stopped = True
    started_at = time.monotonic()
    ui_pid_path = paths.get_runtime_ui_pid_path()
    if stop_remote_access and (runtime_ids or refuse_desktop_managed):
        recorded_pid = _read_pid_file(ui_pid_path)
        if recorded_pid and pid_alive(recorded_pid):
            if runtime_ids:
                refuse_foreign_desktop_process(recorded_pid, "ui", runtime_ids)
            if refuse_desktop_managed:
                refuse_desktop_managed_process(recorded_pid, "ui", require_managed_flag=bool(runtime_ids))
    # End the monitor and startup worker before stopping the connector; with
    # intent preserved, either worker could otherwise respawn it during exit.
    ui_started_at = time.monotonic()
    ui_stopped = stop_process(
        ui_pid_path,
        runtime_ids=runtime_ids,
        part="ui",
        refuse_desktop_managed=refuse_desktop_managed,
    )
    ui_seconds = time.monotonic() - ui_started_at
    if stop_remote_access:
        remote_access_started_at = time.monotonic()
        remote_access_stopped = stop_remote_access_connector()
        remote_access_seconds = time.monotonic() - remote_access_started_at
        logger.info(
            "Shutdown phase=stop_remote_access duration_ms=%d stopped=%s",
            round(remote_access_seconds * 1000),
            remote_access_stopped,
        )
        if timings is not None:
            timings["stop_remote_access_seconds"] = _rounded_seconds(remote_access_seconds)
    else:
        logger.info("Shutdown phase=stop_remote_access duration_ms=0 stopped=true skipped=true")
        if timings is not None:
            timings["stop_remote_access_seconds"] = 0.0
            timings["stop_remote_access_skipped"] = True
    logger.info(
        "Shutdown phase=stop_ui_process duration_ms=%d stopped=%s",
        round(ui_seconds * 1000),
        ui_stopped,
    )
    if timings is not None:
        timings["stop_ui_process_seconds"] = _rounded_seconds(ui_seconds)
        timings["stop_ui_seconds"] = _rounded_seconds(time.monotonic() - started_at)
    logger.info(
        "Shutdown phase=stop_ui duration_ms=%d stopped=%s remote_access_stopped=%s",
        round((time.monotonic() - started_at) * 1000),
        ui_stopped,
        remote_access_stopped,
    )
    return bool(ui_stopped and remote_access_stopped)


class DesktopRuntimePresence(Enum):
    """Whether the desktop Runtime a scoped stop names is running.

    ``MATCH`` comes from the process scan: a service, UI, backend installer
    or OpenCode server carrying the id is running. With none running, the
    service lock decides without its record being read: free is ``ABSENT``,
    held is ``MISMATCH`` (the holder is not a service of this Runtime), and a
    lock that cannot be probed is ``UNKNOWN``. The desktop host mirrors these
    as Mine, Absent, Foreign and Unknown.
    """

    ABSENT = "absent"
    MATCH = "match"
    MISMATCH = "mismatch"
    UNKNOWN = "unknown"


class DesktopRuntimeStopOutcome(Enum):
    """What a scoped stop left behind, decided by the rescan after it."""

    NOT_OURS = "not_ours"
    STOPPED = "stopped"
    FAILED = "failed"


_DESKTOP_STOP_REFUSALS = {
    DesktopRuntimePresence.MISMATCH: "service_runtime_id_mismatch",
    DesktopRuntimePresence.UNKNOWN: "service_identity_unavailable",
}
# A process carrying the id whose command line cannot be read may hold any
# role, so it is never signalled and never counted as stopped.
_UNKNOWN_DESKTOP_ROLE = "unknown"


@dataclass(frozen=True)
class DesktopRuntimeProcess:
    """A process carrying the id: ``role`` is ``service``, ``ui``, ``installer``,
    ``opencode``, ``unknown``, or ``None`` for any other program."""

    pid: int
    role: str | None
    name: str


@dataclass(frozen=True)
class _ScannedDesktopProcess:
    process: psutil.Process
    report: DesktopRuntimeProcess
    # This stop or one of its ancestors: never signalled.
    lineage: bool


@dataclass(frozen=True)
class DesktopRuntimeStopResult:
    """What a stop scoped to one desktop Runtime did.

    ``refusal`` is set when nothing was signalled. ``remaining`` names the
    role processes still carrying the id after the stop, and ``left_running``
    the other programs carrying it, which the stop never signals.
    """

    refusal: str | None = None
    remaining: tuple[DesktopRuntimeProcess, ...] = ()
    left_running: tuple[DesktopRuntimeProcess, ...] = ()
    opencode_stopped: bool = False

    @property
    def failure(self) -> str | None:
        """The first part that did not stop: ``service``, ``ui``, ``installer``, ``opencode`` or ``unknown``."""

        roles = {process.role for process in self.remaining}
        for part in ("service", "ui", "installer", "opencode", _UNKNOWN_DESKTOP_ROLE):
            if part in roles:
                return part
        return None

    @property
    def outcome(self) -> DesktopRuntimeStopOutcome:
        if self.refusal is not None:
            return DesktopRuntimeStopOutcome.NOT_OURS
        if self.failure is not None:
            return DesktopRuntimeStopOutcome.FAILED
        return DesktopRuntimeStopOutcome.STOPPED


# A scan classifies every process carrying the id, and an agent's command line
# is arbitrary text, so each role is the exact argv shape Avibe launches it with.
# Only the arguments Avibe writes decide: the program is whatever interpreter,
# configured executable or shim runs them.
_UI_SERVER_PAYLOAD = "from vibe.ui_server import run_ui_server;"


def _is_ui_server_argv(argv: list[str]) -> bool:
    # `start_ui` and the UI restart run `<python> -c "from vibe.ui_server import run_ui_server; ..."`.
    return len(argv) >= 3 and argv[1] == "-c" and argv[2].startswith(_UI_SERVER_PAYLOAD)


def _is_opencode_serve_argv(argv: list[str]) -> bool:
    # The server manager runs `<agents.opencode.cli_path> serve --hostname=... --port=...`;
    # a shim or wrapper runs it with its own program in front. Those arguments
    # are common to servers, so they decide only for a process the manager stamped.
    return (
        len(argv) >= 4
        and argv[-3] == "serve"
        and argv[-2].startswith("--hostname=")
        and argv[-1].startswith("--port=")
    )


def _is_desktop_service_command(command: str, cwd: str | None) -> bool:
    # The bundle runs vibe/service_main.py. Its argv names the service even
    # after an update has replaced or moved the files it started from.
    try:
        entry = _service_entry_arg_from_argv(shlex.split(command, posix=(os.name != "nt")))
    except ValueError:
        entry = None
    if entry is not None:
        path = Path(entry.strip("\"'"))
        if path.name == "service_main.py" and path.parent.name == "vibe":
            return True
    return _command_looks_like_service_entry(command, cwd=cwd)


def _own_lineage() -> frozenset[int]:
    """This process and its ancestors: started by the desktop host, they carry the id too."""

    lineage = {os.getpid(), os.getppid()}
    try:
        lineage.update(parent.pid for parent in psutil.Process().parents())
    except psutil.Error:
        logger.warning("Could not read every ancestor of this stop", exc_info=True)
    return frozenset(lineage)


def _desktop_process_gone(process: psutil.Process) -> bool:
    try:
        # is_running() compares the birth time psutil read at the scan, so a
        # pid reused since then reads as gone, never as the scanned process.
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False


def _desktop_process_role(process: psutil.Process) -> str | None:
    """Raises ``psutil.NoSuchProcess`` for a process that has exited."""

    from vibe.desktop_runtime import DESKTOP_INSTALLER_ROLE, DESKTOP_OPENCODE_ROLE, DESKTOP_ROLE_ENV

    try:
        stamped_role = process.environ().get(DESKTOP_ROLE_ENV)
        # Every member of a backend install tree inherits the role, whatever
        # program it runs.
        if stamped_role == DESKTOP_INSTALLER_ROLE:
            return "installer"
        argv = [str(part) for part in process.cmdline()]
    except psutil.NoSuchProcess:
        raise
    except (psutil.Error, OSError):
        stamped_role = None
        argv = []
    command = shlex.join(argv)
    if not command:
        if _desktop_process_gone(process):
            raise psutil.NoSuchProcess(process.pid)
        return _UNKNOWN_DESKTOP_ROLE
    if _is_desktop_service_command(command, _process_cwd(process)):
        return "service"
    if _is_ui_server_argv(argv):
        return "ui"
    if stamped_role == DESKTOP_OPENCODE_ROLE and _is_opencode_serve_argv(argv):
        return "opencode"
    return None


def is_desktop_ui(pid: int, runtime_id: str | None) -> bool | None:
    """Whether ``pid`` runs a UI carrying ``runtime_id``, or no Runtime id when that is ``None``.

    A scan knows a UI by the same launch shape. ``None`` when the process
    cannot be read; a process that has exited is no UI.
    """

    from vibe.desktop_runtime import desktop_runtime_id

    try:
        process = psutil.Process(pid)
        role = _desktop_process_role(process)
        if role != "ui":
            return None if role == _UNKNOWN_DESKTOP_ROLE else False
        return desktop_runtime_id(process.environ()) == runtime_id
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return None


class DesktopManagedStopRefused(RuntimeError):
    """A plain terminal ``vibe stop`` targeted a service managed by an installed Avibe Desktop app."""

    def __init__(self, part: str, reason: str = "desktop_managed") -> None:
        super().__init__(f"cannot stop running {part} ({reason})")
        self.part = part
        self.reason = reason


def _desktop_app_still_installed(env: Mapping[str, str]) -> bool:
    """Return True iff the Desktop app named by ``env`` is positively present on disk.

    Derives presence from what the managed runtime's own provenance names:
    - ``AVIBE_DESKTOP_APP_BUNDLE_DIR`` (inside ``Avibe.app/Contents/Resources/runtime``
      on macOS or the Desktop install dir on Windows): missing when the user drags
      ``Avibe.app`` to Trash or uninstalls the app.
    - ``AVIBE_DESKTOP_RUNTIME_ROOT`` (the runtime root directory itself, NOT its
      ``.avibe-runtime.json`` audit marker, which background audits may withdraw
      while a healthy daemon continues running): missing when Desktop's private
      Runtime was removed.

    Requires at least one provenance directory to be named and positively exist
    (if both are named, both must exist). Missing paths or stat ``OSError`` return
    False (not positively known installed) so plain ``vibe stop`` proceeds rather
    than stranding the user.
    """
    from vibe.desktop_runtime import (
        DESKTOP_APP_BUNDLE_DIR_ENV,
        DESKTOP_RUNTIME_ROOT_ENV,
    )

    app_bundle_raw = env.get(DESKTOP_APP_BUNDLE_DIR_ENV, "")
    runtime_root_raw = env.get(DESKTOP_RUNTIME_ROOT_ENV, "")
    checked_any = False

    if app_bundle_raw:
        app_bundle = Path(app_bundle_raw).expanduser()
        if not app_bundle.is_absolute():
            return False
        try:
            if not app_bundle.is_dir():
                return False
        except OSError:
            return False
        checked_any = True

    if runtime_root_raw:
        runtime_root = Path(runtime_root_raw).expanduser()
        if not runtime_root.is_absolute():
            return False
        try:
            if not runtime_root.is_dir():
                return False
        except OSError:
            return False
        checked_any = True

    return checked_any


def desktop_manages_environment(proc_env: Mapping[str, str], *, require_managed_flag: bool = False) -> bool:
    from vibe.desktop_runtime import desktop_runtime_id
    from vibe.upgrade import is_desktop_managed_runtime

    has_provenance = is_desktop_managed_runtime(proc_env) or (
        not require_managed_flag and desktop_runtime_id(proc_env) is not None
    )
    return has_provenance and _desktop_app_still_installed(proc_env)


def _process_is_desktop_managed(pid: int, *, require_managed_flag: bool = False) -> bool | None:
    try:
        proc_env = psutil.Process(pid).environ()
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return None
    return desktop_manages_environment(proc_env, require_managed_flag=require_managed_flag)


def refuse_desktop_managed_process(pid: int, part: str, *, require_managed_flag: bool = False) -> None:
    """Refuse plain ``vibe stop`` only when positively known to belong to an installed Desktop app.

    Unreadable environments (``None``) and processes whose Desktop app is no
    longer installed proceed as plain ``vibe stop`` does on master.
    """
    if _process_is_desktop_managed(pid, require_managed_flag=require_managed_flag) is True:
        raise DesktopManagedStopRefused(part, "desktop_managed")


def desktop_managed_target_state(
    *,
    include_ui: bool = True,
    require_managed_flag: bool = False,
) -> str:
    """Inspect the target service (and UI) on this AVIBE_HOME for Desktop ownership.

    Returns ``"managed"``, ``"unmanaged"``, ``"absent"``, or ``"unknown"``.
    """
    owner_pid = resolve_service_owner_pid()
    target_pids = set(extra_service_process_pids(owner_pid=owner_pid))
    if owner_pid is not None:
        target_pids.add(owner_pid)
    if include_ui:
        ui_pid = _read_pid_file(paths.get_runtime_ui_pid_path())
        if ui_pid and pid_alive(ui_pid):
            target_pids.add(ui_pid)
    if not target_pids:
        return "absent"
    saw_unknown = False
    for pid in sorted(target_pids):
        managed = _process_is_desktop_managed(pid, require_managed_flag=require_managed_flag)
        if managed is True:
            return "managed"
        if managed is None:
            saw_unknown = True
    return "unknown" if saw_unknown else "unmanaged"


class DesktopRuntimeClaimRefused(RuntimeError):
    """A start or stop found a running ``part`` that is not its own Runtime's.

    ``reason`` is ``runtime_id_mismatch`` for a process carrying another id or
    none, and ``identity_unavailable`` when nothing can tell whose it is. The
    process is left as it is.
    """

    def __init__(self, part: str, reason: str) -> None:
        super().__init__(f"the running {part} is not this desktop Runtime's ({reason})")
        self.part = part
        self.reason = reason


def _desktop_runtime_mismatch(pid: int, runtime_ids: frozenset[str]) -> str | None:
    """Why ``pid`` is not a process of the one Runtime ``runtime_ids`` names, or None.

    A caller that can act for two Runtimes acts for neither. A process that has
    exited is nobody's.
    """

    from vibe.desktop_runtime import desktop_runtime_id

    try:
        carried = desktop_runtime_id(psutil.Process(pid).environ())
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError):
        return "identity_unavailable"
    if carried is None or runtime_ids != {carried}:
        return "runtime_id_mismatch"
    return None


def claim_desktop_runtime_process(pid: int, part: str) -> None:
    """Raise ``DesktopRuntimeClaimRefused`` unless ``pid`` is this desktop Runtime's own.

    A start carrying a desktop Runtime id reuses, adopts or replaces only
    processes carrying the same id. A start without one claims as it always has.
    """

    from vibe.desktop_runtime import desktop_runtime_id

    runtime_id = desktop_runtime_id()
    if runtime_id is not None:
        refuse_foreign_desktop_process(pid, part, frozenset({runtime_id}))


def refuse_foreign_desktop_process(pid: int, part: str, runtime_ids: frozenset[str]) -> None:
    """Raise ``DesktopRuntimeClaimRefused`` unless a caller acting for ``runtime_ids`` may act on ``pid``.

    No ids is a caller with no desktop provenance, which acts on anything.
    """

    if not runtime_ids:
        return
    reason = _desktop_runtime_mismatch(pid, runtime_ids)
    if reason is not None:
        raise DesktopRuntimeClaimRefused(part, reason)


def claim_ready_service(ready_pid: int, *, started_pid: int) -> None:
    """Claim the lock holder a start ended up with when it is not the process it asked about.

    A service of another Runtime can take the lock first. The start's own
    record still names the process it created, which is what a rollback stops.
    """

    if ready_pid != started_pid:
        claim_desktop_runtime_process(ready_pid, "service")


def _claim_recorded_ui(pid: int) -> bool:
    """Whether the live ``pid`` the UI record names is a UI server a start may reuse or replace.

    A record naming another program is stale. Under a desktop Runtime id a UI
    server must be that Runtime's, and a pid whose command line cannot be read
    is refused: nothing can tell whose it is.
    """

    from vibe.desktop_runtime import desktop_runtime_id

    is_ui_server = _pid_matches_ui_server(pid)
    if not is_ui_server and desktop_runtime_id() is not None and not get_process_command(pid):
        raise DesktopRuntimeClaimRefused("ui", "identity_unavailable")
    if is_ui_server:
        claim_desktop_runtime_process(pid, "ui")
    return is_ui_server


def ui_started_for(pid: int) -> str | None:
    """The program a change of program started this UI for, "" when none did, None when that cannot be read.

    Every program layer of one app has the same Runtime id. A change starts its
    UI with the layer's name (`vibe/program_layer_switch.py`).
    """

    from core.program_layer import sealed_loader

    loader = sealed_loader()
    if loader is None:
        return None
    try:
        return psutil.Process(pid).environ().get(loader.TRY_ENV) or ""
    except (psutil.Error, OSError):
        return None


def recorded_ui_started_for() -> str | None:
    """`ui_started_for` the recorded UI; None without one."""

    pid = _read_pid_file(paths.get_runtime_ui_pid_path())
    return ui_started_for(pid) if pid else None


def _program_of_the_service() -> str | None:
    """The program whose entry the running service was started with; None without a service, or when unreadable."""

    from core.program_layer import sealed_loader

    loader, pid = sealed_loader(), service_occupant_pid()
    if loader is None or loader.program_home is None or pid is None:
        return None
    try:
        return loader._script(psutil.Process(pid).cmdline(), loader.program_home)[0]
    except (psutil.Error, OSError):
        return None


def _ui_of_another_program(pid: int) -> bool:
    """Whether this UI was started for another program than the service runs.

    A change that was cut off can leave its UI serving while the program before
    is started again. The service decides, not who asks: a start that finds a
    whole new program, service and UI, is itself the program of before.
    """

    from core.program_layer import SEALED, sealed_loader

    started_for = ui_started_for(pid)
    if not started_for:
        return False
    loader = sealed_loader()
    return started_for != (_program_of_the_service() or os.environ.get(loader.TRY_ENV) or loader.active or SEALED)


def claim_desktop_runtime_start(*, include_ui: bool = True) -> None:
    """Raise ``DesktopRuntimeClaimRefused`` unless what a desktop start would reuse or replace is its Runtime's.

    Asked before the start announces anything, so a refused start leaves the
    status as it found it. The service is judged as a stop judges it, and with
    ``include_ui`` the recorded UI as ``start_ui`` judges it. A start without a
    desktop Runtime id claims as it always has.
    """

    from vibe.desktop_runtime import desktop_runtime_id

    runtime_id = desktop_runtime_id()
    if runtime_id is None:
        return
    refusal = desktop_provenance_refusal(include_ui=False, runtime_ids=frozenset({runtime_id}))
    if refusal is not None:
        raise refusal
    ui_pid = _read_pid_file(paths.get_runtime_ui_pid_path())
    if include_ui and ui_pid and pid_alive(ui_pid):
        _claim_recorded_ui(ui_pid)


def _stop_created_process(pid: int, runtime_ids: frozenset[str]) -> bool:
    """Stop ``pid``, created by a start that did not finish, while it is that Runtime's; True once it is gone."""

    if not pid_alive(pid):
        return True
    reason = _desktop_runtime_mismatch(pid, runtime_ids)
    if reason is not None:
        logger.warning("A failed start leaves pid=%s running (%s)", pid, reason)
        return False
    if stop_pid(pid):
        return True
    logger.error("Failed to stop pid=%s, created by a failed start", pid)
    return False


def roll_back_start(service_start: ProcessStartInfo, ui_start: ProcessStartInfo) -> None:
    """Stop what a start that did not finish created, the UI and then its service.

    Created is what the start infos record as not reused. The UI stop leaves the
    tunnel connector alone: a start never brings one up, so any connector alive
    predates it. Under a desktop Runtime id the rollback stops exactly the
    processes the start created, and only while they carry that id: what the
    records name by then may be another Runtime's.
    """

    from vibe.desktop_runtime import desktop_runtime_id

    runtime_id = desktop_runtime_id()
    ui_created = ui_start.pid is not None and not ui_start.reused
    service_created = service_start.pid is not None and not service_start.reused
    if runtime_id is None:
        if ui_created:
            stop_ui(stop_remote_access=False)
        if service_created:
            stop_service()
        return
    runtime_ids = frozenset({runtime_id})
    if ui_created and _stop_created_process(ui_start.pid, runtime_ids):
        _forget_pid_record(paths.get_runtime_ui_pid_path(), ui_start.pid)
    if service_created:
        with _SERVICE_LOCK:
            if _stop_created_process(service_start.pid, runtime_ids):
                _clear_service_pid_reservation(service_start.pid)


def desktop_provenance_refusal(
    *,
    include_ui: bool = True,
    runtime_ids: frozenset[str] | None = None,
) -> DesktopRuntimeClaimRefused | None:
    """Why this caller may not stop or restart the Avibe running here, or None when it may.

    A caller with no desktop provenance manages whatever runs here, as it always
    has. A desktop caller acts only for its own Runtime: every service process,
    and with ``include_ui`` the recorded UI, must carry exactly its id, and a
    service lock held, or not probed, with no process named as its holder is
    refused. With nothing running there is nothing to refuse. ``runtime_ids``
    defaults to this caller's ``desktop_caller_provenance()``.
    """

    from vibe.desktop_runtime import desktop_caller_provenance

    provenance = desktop_caller_provenance() if runtime_ids is None else runtime_ids
    if not provenance:
        return None
    owner_pid = resolve_service_owner_pid()
    if owner_pid is None and desktop_service_lock_presence() is not DesktopRuntimePresence.ABSENT:
        return DesktopRuntimeClaimRefused("service", "identity_unavailable")
    service_pids = set(extra_service_process_pids(owner_pid=owner_pid))
    if owner_pid is not None:
        service_pids.add(owner_pid)
    parts = [("service", pid) for pid in sorted(service_pids)]
    if include_ui:
        ui_pid = _read_pid_file(paths.get_runtime_ui_pid_path())
        if ui_pid and pid_alive(ui_pid):
            parts.append(("ui", ui_pid))
    for part, pid in parts:
        reason = _desktop_runtime_mismatch(pid, provenance)
        if reason is not None:
            return DesktopRuntimeClaimRefused(part, reason)
    return None


def _scan_desktop_runtime(fingerprint: str, lineage: frozenset[int]) -> list[_ScannedDesktopProcess]:
    """This user's processes carrying the id, by role, each with its scan handle."""

    from vibe.desktop_runtime import DESKTOP_RUNTIME_ID_ENV

    scanned: list[_ScannedDesktopProcess] = []
    for process in processes_carrying_marker(fingerprint, marker_env=DESKTOP_RUNTIME_ID_ENV):
        try:
            role = _desktop_process_role(process)
        except psutil.NoSuchProcess:
            continue
        try:
            name = process.name()
        except psutil.Error:
            name = ""
        report = DesktopRuntimeProcess(pid=process.pid, role=role, name=name)
        scanned.append(_ScannedDesktopProcess(process, report, process.pid in lineage))
    return scanned


def desktop_service_lock_presence(while_absent: Callable[[], None] | None = None) -> DesktopRuntimePresence:
    """With no role process carrying the id, whether anything else holds the service lock.

    ``while_absent`` runs holding the free lock, so no service can take it,
    and so publish its status, until it returns.
    """

    try:
        lock_path = get_service_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a+", encoding="utf-8")
    except OSError:
        logger.warning("Could not probe the service instance lock", exc_info=True)
        return DesktopRuntimePresence.UNKNOWN
    with lock_file:
        # Only another holder is a mismatch; a lock call that failed says nothing.
        try:
            taken = _take_service_lock(lock_file)
        except OSError:
            logger.warning("Could not probe the service instance lock", exc_info=True)
            return DesktopRuntimePresence.UNKNOWN
        if not taken:
            return DesktopRuntimePresence.MISMATCH
        try:
            if while_absent is not None:
                while_absent()
        finally:
            _unlock_file(lock_file)
    return DesktopRuntimePresence.ABSENT


def _stop_desktop_processes(processes: list[psutil.Process], timeout: float = 5) -> None:
    """Stop ``processes`` gracefully, then forcefully, through the handles the scan returned.

    ``is_running()`` holds right before every signal, and psutil itself
    refuses to signal a handle whose pid has been reused since the scan.
    """

    phases = (None,) if os.name == "nt" else (signal.SIGTERM, signal.SIGKILL)
    alive = list(processes)
    for sig in phases:
        for process in alive:
            if _desktop_process_gone(process):
                continue
            try:
                if sig is None:
                    logger.info("Terminating desktop Runtime pid=%s", process.pid)
                    process.terminate()
                else:
                    if sig == signal.SIGTERM:
                        write_shutdown_intent(process.pid, signum=signal.SIGTERM, reason="stop_pid")
                    logger.info("Sending managed %s to desktop Runtime pid=%s", signal.Signals(sig).name, process.pid)
                    process.send_signal(sig)
            except psutil.NoSuchProcess:
                continue
            except (psutil.Error, OSError):
                logger.warning("Failed to signal desktop Runtime pid=%s", process.pid, exc_info=True)
        deadline = time.monotonic() + timeout
        while True:
            alive = [process for process in alive if not _desktop_process_gone(process)]
            if not alive or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if not alive:
            return
    logger.error("Desktop Runtime processes did not exit: %s", [process.pid for process in alive])


def _settle_desktop_roles(
    found: list[_ScannedDesktopProcess], left: list[_ScannedDesktopProcess]
) -> list[_ScannedDesktopProcess]:
    """Wait only on survivors, without another machine-wide scan or signal."""

    survivors = {entry.report.pid: entry for entry in left}
    # Losing access to a command line during shutdown must not turn a known
    # service or UI into an unknown. The original handle checks pid reuse.
    for entry in found:
        if entry.report.role in ("service", "ui") and not _desktop_process_gone(entry.process):
            survivors[entry.report.pid] = entry

    deadline = time.monotonic() + 2.0
    while any(entry.report.role is not None for entry in survivors.values()):
        delay = deadline - time.monotonic()
        if delay <= 0:
            break
        time.sleep(min(0.1, delay))
        for pid, entry in list(survivors.items()):
            if entry.report.role is None:
                continue
            if _desktop_process_gone(entry.process):
                del survivors[pid]
            elif entry.report.role == _UNKNOWN_DESKTOP_ROLE:
                try:
                    role = _desktop_process_role(entry.process)
                except psutil.NoSuchProcess:
                    del survivors[pid]
                    continue
                # Reading argv uses the numeric pid, which may have changed
                # hands while we were looking. Never report its successor.
                if _desktop_process_gone(entry.process):
                    del survivors[pid]
                else:
                    report = DesktopRuntimeProcess(pid, role, entry.report.name)
                    survivors[pid] = _ScannedDesktopProcess(entry.process, report, entry.lineage)
    return list(survivors.values())


def desktop_update_controller_owner(runtime_id: str) -> tuple[int, str] | None:
    """Pin the lock owner independently of when its control endpoint is published."""
    from vibe.desktop_runtime import desktop_runtime_id

    try:
        available, pid = service_instance_lock_available()
        if available or pid is None:
            return None
        process = psutil.Process(pid)
        if desktop_runtime_id(process.environ()) != runtime_id:
            return None
        start = process_start_token(pid)
        if start is not None and process.is_running():
            return pid, start
    except (psutil.Error, OSError):
        pass
    return None


def desktop_update_cut_matches_owner(
    owner: tuple[int, str] | None, targets: list[psutil.Process],
) -> bool:
    """The stop snapshot and any service lock occupant must agree with the pin."""
    if owner is None:
        return False
    pid, start = owner
    try:
        if any(p.pid != pid or (p.is_running() and process_start_token(pid) != start) for p in targets):
            return False
        available, holder = service_instance_lock_available()
        # An exited predecessor is fine if the lock is still empty: the stop
        # will only use its previously captured process handles.
        return available or (holder == pid and process_start_token(pid) == start)
    except (psutil.Error, OSError):
        return False


def stop_desktop_runtime(
    runtime_id: str, *, before_signal: Callable[[list[psutil.Process]], None] | None = None,
) -> DesktopRuntimeStopResult:
    """Stop only what the desktop Runtime ``runtime_id`` started.

    Discovery is one scan of this user's processes for the id they inherited
    in ``AVIBE_DESKTOP_RUNTIME_ID``; no pidfile or record is read. This stop
    and its ancestors carry the id when the desktop host started it and are
    never signalled. Service processes stop first, then the UI, each through
    the handle the scan returned; then every backend installer tree of this
    Runtime whose owning UI has exited; then its OpenCode server. A rescan
    decides the outcome after a short grace period for surviving roles.
    Installer staging and records stay for the next claim of their backend root.

    Other programs carrying the id, such as agent CLIs and the tunnel
    connector, are reported and left running. With no role process carrying
    the id, a held service lock refuses the stop and nothing is signalled.

    Role classification guards against accidental collisions, not mimicry.
    An agent process already runs with the user's full authority and could
    signal the service itself, so a process deliberately shaped like a role is
    not a boundary this scan defends. Every descendant of the service inherits
    every variable the service carries, so no inherited marker separates the
    service from its agent tasks: the service is known by its launch shape and
    the id alone. A process carrying the id that runs a file ending in
    ``vibe/service_main.py`` is therefore stopped with the Runtime it belongs to.
    """

    from vibe.desktop_runtime import DESKTOP_RUNTIME_ID_ENV, desktop_runtime_id

    if desktop_runtime_id({DESKTOP_RUNTIME_ID_ENV: runtime_id}) != runtime_id:
        return DesktopRuntimeStopResult(refusal="invalid_runtime_id")
    fingerprint = fingerprint_process_marker(runtime_id)
    lineage = _own_lineage()
    found = _scan_desktop_runtime(fingerprint, lineage)
    if any(entry.report.role is not None for entry in found):
        presence = DesktopRuntimePresence.MATCH
    else:
        presence = desktop_service_lock_presence()
    refusal = _DESKTOP_STOP_REFUSALS.get(presence)
    if refusal is not None:
        return DesktopRuntimeStopResult(refusal=refusal)

    def targets(role: str) -> list[psutil.Process]:
        return [entry.process for entry in found if entry.report.role == role and not entry.lineage]

    # Forward updates bind the handoff to this snapshot, before any signal.
    # Use the captured process handles even if the owner changes after proof.
    service_targets = targets("service")
    if before_signal is not None:
        before_signal(service_targets)
    with _SERVICE_LOCK:
        _stop_desktop_processes(service_targets)
    _stop_desktop_processes(targets("ui"))
    from vibe.desktop_backends import reap_abandoned_desktop_backend_installs

    # A tree whose owner is still alive stays, and the rescan reports it.
    reap_abandoned_desktop_backend_installs(runtime_id)
    opencode = targets("opencode")
    _stop_desktop_processes(opencode)

    left = _settle_desktop_roles(found, _scan_desktop_runtime(fingerprint, lineage))
    return DesktopRuntimeStopResult(
        remaining=tuple(entry.report for entry in left if entry.report.role is not None),
        left_running=tuple(entry.report for entry in left if entry.report.role is None and not entry.lineage),
        opencode_stopped=any(_desktop_process_gone(process) for process in opencode),
    )
